# ui_animations.py
"""Лёгкие микро-анимации на чистом tkinter (after / after_cancel).

Никаких потоков и сторонних зависимостей: каждая анимация — цепочка
``after()``-задач, привязанная к «владельцу» (главное окно или окно
карточки события). Реестр активных таймеров позволяет мгновенно
отменить все задачи при закрытии окна (destroy), чтобы после-колбэки
не пытались трогать уничтоженные виджеты.

Все публичные функции безопасны: сбой анимации (уничтоженный виджет,
отсутствие опции, не-цвет) никогда не ломает работу приложения.
"""
import logging
import tkinter as tk

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Реестр активных таймеров: id(owner) -> (owner, {after_id, ...}).
# ---------------------------------------------------------------------------

_timers = {}


def _register(owner, after_id):
    entry = _timers.setdefault(
        id(owner), [owner, set(), False, _anchor(owner)]
    )
    if after_id is not None:
        entry[1].add(after_id)


def _unregister(owner, after_id):
    entry = _timers.get(id(owner))
    if entry is not None:
        entry[1].discard(after_id)
        if not entry[1]:
            _timers.pop(id(owner), None)


def _alive(owner):
    """Жив ли виджет-владелец (не уничтожен ли его Tk)."""
    if not isinstance(owner, (tk.Widget, tk.Tk, tk.Toplevel)):
        # Тестовые дубли и не-виджеты: анимация не запускается.
        return False
    if "tk" not in vars(owner):
        # Инициализированный Tk-виджет держит интерпретатор в self.tk;
        # его отсутствие значит, что __init__ не вызывался (дубль).
        return False
    try:
        return bool(owner.winfo_exists())
    except (tk.TclError, AttributeError):
        return False


def _anchor(owner):
    """Стабильный якорь для after(): сам toplevel (или сам owner).

    after-колбэки, зарегистрированные на обычном виджете, удаляются Tk
    при уничтожении этого виджета — колбэк никогда не сработает и
    реестр не очистится. Якорь-топлевел живёт дольше, поэтому guarded
    успевает сработать и убрать запись из реестра.
    """
    if isinstance(owner, (tk.Tk, tk.Toplevel)):
        return owner
    try:
        anchor = owner.winfo_toplevel()
    except (tk.TclError, AttributeError):
        return owner
    return anchor if anchor is not None else owner


def _install_destroy_hook(owner):
    """При уничтожении владельца немедленно снять его записи реестра."""
    entry = _timers.get(id(owner))
    if entry is None or entry[2]:
        return
    entry[2] = True

    def on_destroy(event):
        # <Destroy> приходит и от потомков — реагируем только на сам
        # виджет-владелец.
        try:
            if str(event.widget) != str(owner._w):
                return
        except (AttributeError, tk.TclError):
            pass
        cancel(owner)

    try:
        owner.bind("<Destroy>", on_destroy, add="+")
    except (tk.TclError, AttributeError):
        pass


def schedule(owner, ms, callback):
    """after() с регистрацией и авто-очисткой реестра при срабатывании.

    Колбэк оборачивается защитой: если владелец уничтожен, задача
    тихо пропускается (никаких TclError из after-цепочек).
    """
    holder = {}
    anchor = _anchor(owner)
    entry = _timers.setdefault(id(owner), [owner, set(), False, anchor])
    _install_destroy_hook(owner)

    def guarded():
        current = _timers.get(id(owner))
        if current is not None:
            current[1].discard(holder.get("id"))
            if not current[1]:
                _timers.pop(id(owner), None)
        if not _alive(owner):
            return
        callback()

    try:
        after_id = anchor.after(ms, guarded)
    except (tk.TclError, AttributeError):
        _timers.pop(id(owner), None)
        return None
    holder["id"] = after_id
    entry[1].add(after_id)
    return after_id


def cancel(owner):
    """Отменить все анимации, привязанные к этому владельцу.

    after_cancel обязан вызываться на том же виджете, на котором был
    зарегистрирован after (якоре): иначе deletecommand уходит не туда
    и при закрытии окна Tk падает с «can't delete Tcl command».
    """
    entry = _timers.pop(id(owner), None)
    if entry is None:
        return
    anchor = entry[3] if len(entry) > 3 else owner
    for after_id in entry[1]:
        if after_id is None:
            continue
        try:
            anchor.after_cancel(after_id)
        except (tk.TclError, ValueError, KeyError):
            pass


def cancel_all():
    """Отменить все активные анимации приложения (закрытие окна)."""
    for entry in list(_timers.values()):
        cancel(entry[0])


def active_count():
    """Число владельцев с активными анимациями (для тестов/диагностики)."""
    return len(_timers)


# ---------------------------------------------------------------------------
# Чистые функции: easing и интерполяция цвета (тестируются напрямую).
# ---------------------------------------------------------------------------


def ease_out_cubic(t):
    """Ease-out: быстрый старт, мягкое торможение; t в [0, 1]."""
    t = min(1.0, max(0.0, float(t)))
    return 1.0 - (1.0 - t) ** 3


def _hex_to_rgb(color):
    color = color.strip()
    if color.startswith("#") and len(color) == 7:
        return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
    raise ValueError(f"Не hex-цвет: {color!r}")


def _rgb_to_hex(rgb):
    return "#{:02X}{:02X}{:02X}".format(
        *(max(0, min(255, round(v))) for v in rgb)
    )


def interpolate_hex(start, end, t):
    """Линейная интерполяция hex-цветов; t — точка easing-кривой."""
    a = _hex_to_rgb(start)
    b = _hex_to_rgb(end)
    return _rgb_to_hex(
        av + (bv - av) * t for av, bv in zip(a, b)
    )


# ---------------------------------------------------------------------------
# Помощники для CTk-виджетов: чтение текущего цвета и нормализация.
# ---------------------------------------------------------------------------


def _current_color(widget, option):
    """Текущее значение цветовой опции как hex или None (не цвет/прозрачно)."""
    try:
        value = widget.cget(option)
    except (tk.TclError, AttributeError):
        return None
    if isinstance(value, (tuple, list)):
        # CTk хранит (light, dark); берём активный режим.
        import customtkinter as ctk

        index = 0 if ctk.get_appearance_mode() == "Light" else 1
        value = value[min(index, len(value) - 1)]
    if not isinstance(value, str) or not value.startswith("#"):
        return None
    try:
        _hex_to_rgb(value)
    except ValueError:
        return None
    return value


def _set_color(widget, option, hex_color):
    try:
        widget.configure(**{option: hex_color})
    except (tk.TclError, AttributeError, ValueError):
        logger.debug(
            "Не удалось перекрасить %s.%s", widget, option, exc_info=True
        )


# ---------------------------------------------------------------------------
# Анимации.
# ---------------------------------------------------------------------------


def tween_color(owner, widget, option, target, duration_ms=180, steps=7,
                on_done=None):
    """Плавный переход цветовой опции виджета к target (ease-out).

    Не-цветные или прозрачные текущие значения просто заменяются
    целевым цветом без анимации.
    """
    if not _alive(owner):
        return
    start = _current_color(widget, option)
    try:
        _hex_to_rgb(target)
    except ValueError:
        return
    if start is None or start == target or steps < 1 or duration_ms <= 0:
        _set_color(widget, option, target)
        if on_done is not None:
            on_done()
        return

    interval = max(1, duration_ms // steps)
    state = {"step": 0, "after_id": None}

    def step():
        state["step"] += 1
        t = ease_out_cubic(state["step"] / steps)
        _set_color(widget, option, interpolate_hex(start, target, t))
        if state["step"] >= steps:
            _unregister(owner, state["after_id"])
            if on_done is not None:
                on_done()
            return
        state["after_id"] = schedule(owner, interval, step)

    state["after_id"] = schedule(owner, interval, step)


def hover_tween(widget, option, base_color, hover_color, duration_ms=160):
    """Плавное затемнение/возврат цвета при наведении курсора."""
    widget.bind(
        "<Enter>",
        lambda _e: tween_color(
            widget, widget, option, hover_color, duration_ms
        ),
        add="+",
    )
    widget.bind(
        "<Leave>",
        lambda _e: tween_color(
            widget, widget, option, base_color, duration_ms
        ),
        add="+",
    )


def pulse_start(owner, widget, option, color_a, color_b, period_ms=600):
    """Бесконечная пульсация (загрузка). Возвращает функцию остановки.

    Остановка возвращает исходный цвет color_a; отменяется также через
    cancel(owner) / cancel_all().
    """
    if not _alive(owner):
        return lambda: None
    state = {"show_a": True, "after_id": None, "stopped": False}

    def cycle():
        if state["stopped"] or not _alive(owner):
            _unregister(owner, state["after_id"])
            return
        state["show_a"] = not state["show_a"]
        target = color_a if state["show_a"] else color_b
        state["after_id"] = schedule(
            owner, period_ms // 2,
            lambda: tween_color(
                owner, widget, option, target,
                duration_ms=period_ms // 2, on_done=cycle,
            ),
        )

    cycle()

    def stop():
        state["stopped"] = True
        if state["after_id"] is not None:
            try:
                owner.after_cancel(state["after_id"])
            except (tk.TclError, ValueError, KeyError):
                pass
            _unregister(owner, state["after_id"])
        if _alive(owner):
            _set_color(widget, option, color_a)

    return stop


def _parse_number_text(text):
    """'123' / '12.5%' / '+3.4%' → (float, prefix, suffix, decimals)."""
    text = (text or "").strip()
    if not text or text == "—":
        return None, "", "", 0
    prefix = ""
    if text[0] in "+-":
        prefix, text = text[0], text[1:]
    suffix = "%" if text.endswith("%") else ""
    if suffix:
        text = text[:-1]
    try:
        value = float(text)
    except ValueError:
        return None, "", "", 0
    decimals = len(text.split(".")[1]) if "." in text else 0
    return value, prefix, suffix, decimals


def count_up(owner, label, target_text, duration_ms=260, steps=8):
    """Count-Up для KPI-чисел: предыдущее значение пробегает к новому.

    Работает для текстов вида «123», «12.5%», «+3.4%» (и «—»):
    числовой суффикс и знак сохраняются, точность — по целевому
    формату. Всё остальное выставляется мгновенно.
    """
    if not _alive(owner):
        # Владелец не жив (тестовый дубль, закрытое окно): значение
        # всё равно выставляется синхронно, чтобы состояние метки
        # оставалось согласованным.
        try:
            label.configure(text=target_text)
        except (tk.TclError, AttributeError):
            pass
        return
    target_value, prefix, suffix, decimals = _parse_number_text(target_text)
    previous, _p, _s, _d = _parse_number_text(
        getattr(label, "_anim_value", None)
    )
    label._anim_value = target_text

    def set_text(text):
        label.configure(text=text)

    def fmt(value):
        if decimals:
            return f"{prefix}{value:.{decimals}f}{suffix}"
        return f"{prefix}{round(value)}{suffix}"

    if (
        target_value is None or previous is None
        or steps < 1 or duration_ms <= 0 or previous == target_value
    ):
        set_text(target_text)
        return

    interval = max(1, duration_ms // steps)
    state = {"step": 0, "after_id": None}

    def step():
        state["step"] += 1
        t = ease_out_cubic(state["step"] / steps)
        set_text(fmt(previous + (target_value - previous) * t))
        if state["step"] >= steps:
            _unregister(owner, state["after_id"])
            set_text(target_text)
            return
        state["after_id"] = schedule(owner, interval, step)

    state["after_id"] = schedule(owner, interval, step)


def animate_progress(owner, duration_ms=350, steps=10, update=None,
                     on_done=None):
    """Generic ease-out прогресс 0→1 с колбэком update(fraction)."""
    if update is None or not _alive(owner):
        if update is not None:
            update(1.0)
        if on_done is not None:
            on_done()
        return
    if steps < 1 or duration_ms <= 0:
        update(1.0)
        if on_done is not None:
            on_done()
        return
    interval = max(1, duration_ms // steps)
    state = {"step": 0, "after_id": None}

    def step():
        state["step"] += 1
        t = ease_out_cubic(state["step"] / steps)
        update(t)
        if state["step"] >= steps:
            _unregister(owner, state["after_id"])
            if on_done is not None:
                on_done()
            return
        state["after_id"] = schedule(owner, interval, step)

    state["after_id"] = schedule(owner, interval, step)


def tween_height(owner, widget, target_height, duration_ms=200, steps=8,
                 on_done=None):
    """Плавное изменение высоты виджета (раскрытие/сворачивание секций)."""
    if not _alive(owner):
        return
    try:
        start = widget.winfo_height()
        if start <= 1:
            start = 0
    except (tk.TclError, AttributeError):
        return
    if steps < 1 or duration_ms <= 0:
        widget.configure(height=max(0, round(target_height)))
        if on_done is not None:
            on_done()
        return
    interval = max(1, duration_ms // steps)
    state = {"step": 0, "after_id": None}

    def step():
        state["step"] += 1
        t = ease_out_cubic(state["step"] / steps)
        height = start + (target_height - start) * t
        try:
            widget.configure(height=max(0, round(height)))
        except (tk.TclError, AttributeError):
            _unregister(owner, state["after_id"])
            return
        if state["step"] >= steps:
            _unregister(owner, state["after_id"])
            if on_done is not None:
                on_done()
            return
        state["after_id"] = schedule(owner, interval, step)

    state["after_id"] = schedule(owner, interval, step)


# ---------------------------------------------------------------------------
# Toast-уведомления о новых сигналах «● СТАВИТЬ».
# ---------------------------------------------------------------------------


class SignalToast:
    """Всплывающее уведомление в правом нижнем углу окна.

    Плавное появление (alpha), автоскрытие через ``autohide_ms`` и
    переход к матчу по клику через ``on_click``. Все таймеры идут
    через реестр ui_animations: при закрытии окна-владельца
    cancel_all() гасит их до того, как колбэки тронут виджеты.
    """

    FADE_STEP_MS = 30
    FADE_STEPS = 7
    MARGIN = 24

    def __init__(
        self, master, title, message, on_click=None, autohide_ms=6000,
        bg="#232741", fg="#F5F6FA", accent="#5B5CE6", offset_y=0,
    ):
        self._on_click = on_click
        self._closed = False
        self._alpha = 0.0
        self.offset_y = offset_y
        self.window = tk.Toplevel(master)
        self.window.withdraw()
        try:
            self.window.overrideredirect(True)
            self.window.attributes("-topmost", True)
        except tk.TclError:
            pass
        frame = tk.Frame(
            self.window, bg=bg,
            highlightbackground=accent, highlightthickness=1,
        )
        frame.pack(fill="both", expand=True)
        self._title_label = tk.Label(
            frame, text=title, bg=bg, fg=accent, anchor="w",
            font=("Segoe UI", 10, "bold"), justify="left",
        )
        self._title_label.pack(fill="x", padx=14, pady=(10, 2))
        self._message_label = tk.Label(
            frame, text=message, bg=bg, fg=fg, anchor="w",
            font=("Segoe UI", 10), justify="left", wraplength=300,
        )
        self._message_label.pack(fill="x", padx=14, pady=(0, 10))
        for widget in (self.window, frame, self._title_label,
                       self._message_label):
            widget.bind("<Button-1>", self._handle_click)
            widget.configure(cursor="hand2")
        self._place_bottom_right()
        self._set_alpha(0.0)
        self.window.deiconify()
        schedule(self.window, 0, self._fade_in)
        schedule(self.window, autohide_ms, self._close)

    # -- размещение ----------------------------------------------------

    def _place_bottom_right(self):
        try:
            self.window.update_idletasks()
            width = max(self.window.winfo_reqwidth(), 320)
            height = self.window.winfo_reqheight()
            x = (
                self.window.master.winfo_rootx()
                + self.window.master.winfo_width()
                - width - self.MARGIN
            )
            y = (
                self.window.master.winfo_rooty()
                + self.window.master.winfo_height()
                - height - self.MARGIN - self.offset_y
            )
            self.window.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        except tk.TclError:
            pass

    # -- анимация и закрытие -------------------------------------------

    def _set_alpha(self, value):
        self._alpha = value
        try:
            self.window.attributes("-alpha", value)
        except (tk.TclError, KeyError):
            pass  # платформа без alpha: показываем без плавности

    def _fade_in(self):
        if self._closed:
            return
        step = 1.0 / self.FADE_STEPS
        target = min(1.0, self._alpha + step)
        self._set_alpha(target)
        if target < 1.0:
            schedule(self.window, self.FADE_STEP_MS, self._fade_in)

    def _handle_click(self, _event):
        callback = self._on_click
        self._close()
        if callback is not None:
            try:
                callback()
            except tk.TclError:
                pass

    def _close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.window.destroy()
        except tk.TclError:
            pass
