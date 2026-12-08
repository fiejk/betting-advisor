# test_ui_animations.py
"""Юнит-тесты ui_animations (интерполяция, easing, реестр таймеров)
и обновлённой темы ui_theme (палитра, радиусы, шрифты)."""
import time
import unittest

import tkinter as tk

import ui_animations
import ui_theme

try:
    _probe = tk.Tk()
    _probe.destroy()
    TK_AVAILABLE = True
except tk.TclError:
    TK_AVAILABLE = False


class HexInterpolationTests(unittest.TestCase):
    def test_black_to_white_midpoint_is_gray(self):
        self.assertEqual(
            ui_animations.interpolate_hex("#000000", "#FFFFFF", 0.5),
            "#808080",
        )

    def test_endpoints_are_exact(self):
        self.assertEqual(
            ui_animations.interpolate_hex("#4F46E5", "#4F46E5", 0.7),
            "#4F46E5",
        )
        self.assertEqual(
            ui_animations.interpolate_hex("#0B0D14", "#0B0D14", 0.3),
            "#0B0D14",
        )

    def test_interpolation_is_monotonic_per_channel(self):
        previous = ui_animations.interpolate_hex("#11131E", "#F1F5F9", 0.0)
        for step in range(1, 11):
            current = ui_animations.interpolate_hex(
                "#11131E", "#F1F5F9", step / 10
            )
            self.assertGreaterEqual(current, previous)
            previous = current

    def test_invalid_color_raises_value_error(self):
        with self.assertRaises(ValueError):
            ui_animations.interpolate_hex("transparent", "#FFFFFF", 0.5)


class EasingTests(unittest.TestCase):
    def test_endpoints(self):
        self.assertEqual(ui_animations.ease_out_cubic(0.0), 0.0)
        self.assertAlmostEqual(ui_animations.ease_out_cubic(1.0), 1.0)

    def test_midpoint_faster_than_linear(self):
        self.assertGreater(ui_animations.ease_out_cubic(0.5), 0.5)

    def test_monotonic_and_bounded(self):
        previous = -1.0
        for step in range(11):
            value = ui_animations.ease_out_cubic(step / 10)
            self.assertGreaterEqual(value, previous)
            self.assertLessEqual(value, 1.0)
            previous = value

    def test_clamps_out_of_range(self):
        self.assertEqual(ui_animations.ease_out_cubic(-2.0), 0.0)
        self.assertEqual(ui_animations.ease_out_cubic(5.0), 1.0)


@unittest.skipUnless(TK_AVAILABLE, "Tk display is not available")
class AnimationRegistryTests(unittest.TestCase):
    """Реестр after-таймеров: отмена без исключений и утечек."""

    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        ui_animations.cancel_all()
        self.root.destroy()

    def test_cancel_clears_registry_and_fires_nothing(self):
        fired = []
        for _ in range(5):
            ui_animations.schedule(
                self.root, 20, lambda: fired.append(1)
            )
        self.assertEqual(ui_animations.active_count(), 1)
        ui_animations.cancel(self.root)
        self.assertEqual(ui_animations.active_count(), 0)
        # Прокачиваем цикл событий: отменённые задачи не срабатывают.
        deadline = time.monotonic() + 0.2
        while time.monotonic() < deadline:
            self.root.update()
        self.assertEqual(fired, [])

    def test_cancel_all_with_destroyed_owner_is_safe(self):
        owner = tk.Toplevel(self.root)
        ui_animations.schedule(owner, 15, lambda: None)
        owner.destroy()
        # Хозяин уничтожен: cancel_all не должен бросать исключений.
        ui_animations.cancel_all()
        self.assertEqual(ui_animations.active_count(), 0)

    def test_callback_on_destroyed_widget_is_guarded(self):
        frame = tk.Frame(self.root)
        fired = []

        def safe_root_callback():
            fired.append("root")

        def must_not_fire():
            fired.append("frame")

        ui_animations.schedule(self.root, 15, safe_root_callback)
        ui_animations.schedule(frame, 15, must_not_fire)
        frame.destroy()
        deadline = time.monotonic() + 0.2
        while time.monotonic() < deadline:
            self.root.update()
        self.assertNotIn("frame", fired)
        self.assertEqual(ui_animations.active_count(), 0)

    def test_tween_color_reaches_target(self):
        button = tk.Button(self.root, bg="#161926")
        done = []
        ui_animations.tween_color(
            self.root, button, "bg", "#5B5CE6",
            duration_ms=40, steps=3,
            on_done=lambda: done.append(True),
        )
        deadline = time.monotonic() + 2.0
        while not done and time.monotonic() < deadline:
            self.root.update()
        self.assertTrue(done)
        self.assertEqual(button.cget("bg"), "#5B5CE6")
        self.assertEqual(ui_animations.active_count(), 0)

    def test_tween_color_with_non_color_falls_back_to_target(self):
        # «gray» — валидное имя цвета на всех платформах, но не hex:
        # tween_color должен просто выставить целевой цвет.
        frame = tk.Frame(self.root, bg="gray")
        ui_animations.tween_color(
            self.root, frame, "bg", "#161926", duration_ms=40, steps=3,
        )
        self.root.update()
        self.assertEqual(frame.cget("bg"), "#161926")

    def test_pulse_stop_restores_base_color(self):
        button = tk.Button(self.root, bg="#5B5CE6")
        stop = ui_animations.pulse_start(
            self.root, button, "bg", "#5B5CE6", "#6E6FF5", period_ms=40,
        )
        deadline = time.monotonic() + 0.2
        while time.monotonic() < deadline:
            self.root.update()
        stop()
        deadline = time.monotonic() + 1.0
        while ui_animations.active_count() and time.monotonic() < deadline:
            self.root.update()
        self.assertEqual(button.cget("bg"), "#5B5CE6")
        self.assertEqual(ui_animations.active_count(), 0)

    def test_count_up_reaches_target_text(self):
        label = tk.Label(self.root, text="0")
        ui_animations.count_up(
            self.root, label, "7", duration_ms=40, steps=3,
        )
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            self.root.update()
            if label.cget("text") == "7":
                break
        self.assertEqual(label.cget("text"), "7")

    def test_count_up_instant_for_non_numeric(self):
        label = tk.Label(self.root, text="—")
        ui_animations.count_up(self.root, label, "—", duration_ms=40)
        self.assertEqual(label.cget("text"), "—")

    def test_count_up_without_alive_owner_sets_final_text(self):
        class Dummy:
            pass

        class LabelDummy:
            def __init__(self):
                self.text = None

            def configure(self, **kwargs):
                self.text = kwargs.get("text")

        dummy = LabelDummy()
        ui_animations.count_up(Dummy(), dummy, "42", duration_ms=40)
        self.assertEqual(dummy.text, "42")


class ThemeTokensTests(unittest.TestCase):
    def test_palette_dark_values(self):
        colors = ui_theme.THEME_COLORS
        self.assertEqual(colors["main"][1], "#0B0D14")
        self.assertEqual(colors["sidebar"][1], "#11131E")
        self.assertEqual(colors["card"][1], "#161926")
        self.assertEqual(colors["hover"][1], "#1E2233")
        self.assertEqual(colors["border"][1], "#23273A")
        self.assertEqual(colors["accent"][1], "#5B5CE6")
        self.assertEqual(colors["accent_hover"][1], "#6E6FF5")
        self.assertEqual(colors["hero_text"][1], "#34D399")
        self.assertEqual(colors["negative"][1], "#FB7185")
        self.assertEqual(colors["unpriced"][1], "#FBBF24")

    def test_palette_light_values(self):
        colors = ui_theme.THEME_COLORS
        self.assertEqual(colors["main"][0], "#F4F6FB")
        self.assertEqual(colors["card"][0], "#FFFFFF")
        self.assertEqual(colors["border"][0], "#E2E8F0")
        self.assertEqual(colors["accent"][0], "#5B5CE6")

    def test_geometry_tokens(self):
        self.assertEqual(ui_theme.RADIUS["pill"], 16)
        self.assertEqual(ui_theme.RADIUS["kpi"], 14)
        self.assertEqual(ui_theme.TREE_ROW_HEIGHT_PX, 42)
        self.assertEqual(ui_theme.TREE_FONT_SIZE, 12)

    @unittest.skipUnless(TK_AVAILABLE, "Tk display is not available")
    def test_font_candidates_and_defaults(self):
        root = tk.Tk()
        root.withdraw()
        try:
            self.assertIn(ui_theme.FONT_FAMILY, ui_theme.UI_FONT_CANDIDATES)
            self.assertIn(
                ui_theme.MONO_FONT_FAMILY, ui_theme.MONO_FONT_CANDIDATES
            )
            self.assertEqual(
                ui_theme.mono_font(12).cget("family"),
                ui_theme.MONO_FONT_FAMILY,
            )
        finally:
            root.destroy()

    @unittest.skipUnless(TK_AVAILABLE, "Tk display is not available")
    def test_resolve_fonts_is_idempotent(self):
        root = tk.Tk()
        root.withdraw()
        try:
            ui_theme.resolve_fonts(root)
            first = ui_theme.FONT_FAMILY
            ui_theme.resolve_fonts(root)
            self.assertEqual(ui_theme.FONT_FAMILY, first)
        finally:
            root.destroy()

    def test_theme_keys_are_light_dark_pairs(self):
        for name, pair in ui_theme.THEME_COLORS.items():
            self.assertIsInstance(pair, tuple, name)
            self.assertEqual(len(pair), 2, name)
            for value in pair:
                self.assertTrue(value.startswith("#"), name)


if __name__ == "__main__":
    unittest.main()
