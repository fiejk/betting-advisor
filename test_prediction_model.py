import os
import sys
import math
import logging
import logging.handlers
import source_health
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import queue
from threading import Barrier, BrokenBarrierError, Event, Lock
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sqlite3
import unittest
from tkinter import ttk
from unittest.mock import Mock, patch

import requests

try:
    _probe = __import__("tkinter").Tk()
    _probe.destroy()
    TK_AVAILABLE = True
except Exception:
    # На CI без дисплея (ubuntu-latest без xvfb) Tk недоступен —
    # реальные рендеры карточки и темы пропускаются, а не падают.
    TK_AVAILABLE = False


@contextmanager
def _temp_database():
    """Isolated SQLite database file for the duration of a test."""
    with TemporaryDirectory() as tmp:
        previous_path = os.environ.get("BETTING_ADVISOR_DB")
        os.environ["BETTING_ADVISOR_DB"] = str(Path(tmp) / "test.db")
        try:
            database.clear_team_stats_cache()
            database.close_connection_pool()
            assert database.init_db(), "Temporary database failed to initialize."
            yield os.environ["BETTING_ADVISOR_DB"]
        finally:
            database.close_connection_pool()
            database.clear_team_stats_cache()
            if previous_path is None:
                os.environ.pop("BETTING_ADVISOR_DB", None)
            else:
                os.environ["BETTING_ADVISOR_DB"] = previous_path


import backtest_metrics
import config
import database
import data_collector
import espn_client
import event_card
import filters
import gui
import ui_theme
import odds_collector
import predictor


class ConfigurationTests(unittest.TestCase):
    def test_database_path_defaults_to_appdata(self):
        # config.get_app_data_dir() reads APPDATA only on Windows, so the
        # platform is mocked: the expectation must hold on Linux/macOS too.
        with patch.dict(os.environ, {"APPDATA": "Z:/Users/test"}), \
                patch.object(config.sys, "platform", "win32"):
            path = database._default_db_path()
        self.assertEqual(
            path.replace("\\", "/"),
            "Z:/Users/test/betting_advisor/betting_advisor.db",
        )

    def test_database_path_env_override_wins(self):
        with patch.dict(
            os.environ, {"BETTING_ADVISOR_DB": "D:/data/custom.db"}
        ):
            self.assertEqual(database._db_path(), "D:/data/custom.db")
        with patch.dict(os.environ, {"BETTING_ADVISOR_DB": "  "}):
            self.assertEqual(
                database._db_path(), database._default_db_path()
            )

    def test_support_url_is_configured_for_boosty(self):
        self.assertEqual(config.SUPPORT_URL, "https://boosty.to")
        self.assertTrue(gui.BettingAdvisorApp._open_support_page)

    def test_removed_football_api_settings_are_not_exported(self):
        self.assertFalse(hasattr(config, "FOOTBALL_API_KEY"))
        self.assertFalse(hasattr(config, "ESPN_SOCCER_LEAGUE"))

    def test_logs_are_written_to_a_rotating_appdata_file(self):
        file_handlers = [
            handler
            for handler in logging.getLogger().handlers
            if isinstance(handler, logging.handlers.RotatingFileHandler)
        ]
        self.assertEqual(len(file_handlers), 1)
        handler = file_handlers[0]
        self.assertTrue(
            handler.baseFilename.replace("\\", "/").endswith(
                "betting_advisor/logs/betting_advisor.log"
            )
        )
        self.assertEqual(handler.maxBytes, 2 * 1024 * 1024)
        self.assertEqual(handler.backupCount, 5)


class BacktestMetricsTests(unittest.TestCase):
    """Brier Score и Log Loss по осевшим прогнозам (backtest_metrics.py)."""

    def test_brier_score_known_values(self):
        # ((0.8-1)^2 + (0.4-0)^2) / 2 = (0.04 + 0.16) / 2 = 0.1
        self.assertAlmostEqual(
            backtest_metrics.brier_score([0.8, 0.4], [1, 0]), 0.1
        )

    def test_log_loss_known_values(self):
        # -ln(0.8) = 0.2231..., -ln(0.6) = 0.5108...
        value = backtest_metrics.log_loss([0.8, 0.4], [1, 0])
        self.assertAlmostEqual(value, 0.3669845875401002, places=12)

    def test_perfect_prediction_scores_zero_brier(self):
        self.assertEqual(
            backtest_metrics.brier_score([1.0, 0.0], [1, 0]), 0.0
        )

    def test_brier_and_log_loss_reject_bad_input(self):
        with self.assertRaises(ValueError):
            backtest_metrics.brier_score([], [])
        with self.assertRaises(ValueError):
            backtest_metrics.brier_score([0.5], [1, 0])
        with self.assertRaises(ValueError):
            backtest_metrics.brier_score([1.2], [1])
        with self.assertRaises(ValueError):
            backtest_metrics.log_loss([0.5], [2])

    def test_devig_proportional_normalization(self):
        # 1/1.8 + 1/2.2 = 1.0101..., p_home = 0.5556/1.0101 = 0.55
        probabilities = backtest_metrics.devig([1.8, 2.2])
        self.assertAlmostEqual(probabilities[0], 0.55, places=12)
        self.assertAlmostEqual(sum(probabilities), 1.0, places=12)
        with self.assertRaises(ValueError):
            backtest_metrics.devig([])
        with self.assertRaises(ValueError):
            backtest_metrics.devig([1.0])

    def test_evaluate_prediction_rows_model_vs_market(self):
        rows = [
            #won: model 0.8 при коэффициенте 2.0 (implied 0.5)
            {"status": "won", "model_prob": 0.8, "odds": 2.0},
            # lost: model 0.4 при коэффициенте 2.0 (implied 0.5)
            {"status": "lost", "model_prob": 0.4, "odds": 2.0},
            # push и некорректные строки не учитываются
            {"status": "push", "model_prob": 0.5, "odds": 2.0},
            {"status": "pending", "model_prob": 0.5, "odds": 2.0},
            {"status": "won", "model_prob": "abc", "odds": 2.0},
        ]
        result = backtest_metrics.evaluate_prediction_rows(rows)
        self.assertEqual(result["count"], 2)
        self.assertAlmostEqual(result["brier_model"], 0.1)
        self.assertAlmostEqual(
            result["brier_market"],
            ((0.5 - 1) ** 2 + (0.5 - 0) ** 2) / 2,
        )
        self.assertLess(result["brier_model"], result["brier_market"])

    def test_evaluate_prediction_rows_prefers_market_prob(self):
        rows = [
            {
                "status": "won",
                "model_prob": 0.8,
                "odds": 2.0,
                "market_prob": 0.6,
            },
        ]
        result = backtest_metrics.evaluate_prediction_rows(rows)
        self.assertAlmostEqual(result["brier_market"], 0.4 ** 2)
        # 1/odds не должен использоваться, когда market_prob задан.
        self.assertNotAlmostEqual(result["brier_market"], 0.25)

    def test_evaluate_prediction_rows_empty_result(self):
        self.assertEqual(
            backtest_metrics.evaluate_prediction_rows(
                [{"status": "push", "model_prob": 0.5, "odds": 2.0}]
            ),
            {"count": 0},
        )


class AppDataDirTests(unittest.TestCase):
    """Кроссплатформенный каталог данных (config.get_app_data_dir)."""

    def test_windows_uses_appdata(self):
        with patch.dict(os.environ, {"APPDATA": "Z:/Users/test"}), \
                patch("sys.platform", "win32"):
            path = config.get_app_data_dir()
        self.assertEqual(path.as_posix(), "Z:/Users/test/betting_advisor")

    def test_windows_falls_back_to_home(self):
        with patch.dict(os.environ), \
                patch("sys.platform", "win32"):
            os.environ.pop("APPDATA", None)
            path = config.get_app_data_dir()
        self.assertEqual(
            path, Path.home() / "betting_advisor",
        )

    def test_macos_uses_application_support(self):
        with patch.dict(os.environ, {"APPDATA": "Z:/Users/test"}), \
                patch("sys.platform", "darwin"):
            path = config.get_app_data_dir()
        self.assertEqual(
            path,
            Path.home() / "Library" / "Application Support" / "betting_advisor",
        )

    def test_linux_uses_xdg_data_home(self):
        with patch.dict(
            os.environ, {"XDG_DATA_HOME": "/tmp/custom-data"}
        ), patch("sys.platform", "linux"):
            path = config.get_app_data_dir()
        self.assertEqual(path.as_posix(), "/tmp/custom-data/betting_advisor")

    def test_linux_falls_back_to_local_share(self):
        with patch.dict(os.environ), patch("sys.platform", "linux"):
            os.environ.pop("XDG_DATA_HOME", None)
            path = config.get_app_data_dir()
        self.assertEqual(
            path, Path.home() / ".local" / "share" / "betting_advisor",
        )

    def test_default_db_path_follows_app_data_dir(self):
        with patch.dict(os.environ, {"APPDATA": "Z:/Users/test"}), \
                patch("sys.platform", "win32"):
            self.assertEqual(
                database._default_db_path(),
                str(Path("Z:/Users/test/betting_advisor/betting_advisor.db")),
            )


class AppIconPngTests(unittest.TestCase):
    """PNG-иконка 256×256 для macOS/Linux (scripts/make_app_icon.py)."""

    @staticmethod
    def _load_make_app_icon():
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "make_app_icon",
            Path(__file__).resolve().parent / "scripts" / "make_app_icon.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _read_png_header(data):
        import struct
        assert data[:8] == b"\x89PNG\r\n\x1a\n", "Нет подписи PNG"
        width, height = struct.unpack(">II", data[16:24])
        return width, height

    def test_assets_contain_256_png_icon(self):
        path = Path(__file__).resolve().parent / "assets" / "app_icon.png"
        self.assertTrue(path.is_file(), "Запустите scripts/make_app_icon.py")
        width, height = self._read_png_header(path.read_bytes())
        self.assertEqual((width, height), (256, 256))

    def test_build_png_writes_valid_256_png(self):
        make_app_icon = self._load_make_app_icon()
        size = make_app_icon.FINAL
        pixels = [(255, 0, 0, 255)] * (size * size)
        with TemporaryDirectory() as tmp:
            out = make_app_icon.build_png(
                Path(tmp) / "assets" / "app_icon.png",
                canvas_pixels=pixels,
                canvas_size=size,
            )
            data = out.read_bytes()
        self.assertEqual(out.name, "app_icon.png")
        width, height = self._read_png_header(data)
        self.assertEqual((width, height), (256, 256))

    def test_encode_png_roundtrip(self):
        import zlib
        make_app_icon = self._load_make_app_icon()
        size = 8
        pixels = [(i * 16 % 256, 32, 64, 255) for i in range(size * size)]
        data = make_app_icon.encode_png(pixels, size)
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        # IHDR: цветовой тип 6 (RGBA), битовая глубина 8.
        self.assertEqual(data[24:26], b"\x08\x06")
        idat_start = data.index(b"IDAT") + 4
        idat_end = data.index(b"IEND") - 4  # перед CRC чанка IEND
        raw = zlib.decompress(data[idat_start:idat_end])
        stride = 1 + size * 4
        self.assertEqual(len(raw), stride * size)
        self.assertEqual(raw[1:5], bytes((0, 32, 64, 255)))


class PredictionModelTests(unittest.TestCase):
    def setUp(self):
        predictor.clear_score_matrix_cache()
        self.goal_stats = [
            {
                "team_role": "home_team",
                "venue": "home",
                "match_count": 5,
                "goals_for_avg": 2.0,
                "goals_against_avg": 1.0,
                "league_home_avg": 1.5,
                "league_away_avg": 1.2,
            },
            {
                "team_role": "home_team",
                "venue": "away",
                "match_count": 0,
                "goals_for_avg": None,
                "goals_against_avg": None,
                "league_home_avg": 1.5,
                "league_away_avg": 1.2,
            },
            {
                "team_role": "away_team",
                "venue": "home",
                "match_count": 0,
                "goals_for_avg": None,
                "goals_against_avg": None,
                "league_home_avg": 1.5,
                "league_away_avg": 1.2,
            },
            {
                "team_role": "away_team",
                "venue": "away",
                "match_count": 5,
                "goals_for_avg": 1.0,
                "goals_against_avg": 1.6,
                "league_home_avg": 1.5,
                "league_away_avg": 1.2,
            },
        ]

    def test_poisson_rates_use_smoothed_venue_strengths(self):
        with patch.object(predictor, "get_team_goal_stats", return_value=self.goal_stats):
            matrix = predictor.get_score_probability_matrix(
                "football", "Chelsea", "Liverpool"
            )

        self.assertIsNotNone(matrix)
        expected_home_rate = 1.75 * 1.55 / 1.5
        expected_away_rate = 1.1 * 1.1 / 1.2
        # С v6.2.0 матрица включает поправку Диксона–Коулза, поэтому
        # эталон строится из тех же пуассоновских распределений и
        # проходит через ту же поправку.
        base = predictor._score_matrix(
            [
                math.exp(-expected_home_rate) * expected_home_rate ** goals
                / math.factorial(goals)
                for goals in range(predictor.MAX_GOALS + 1)
            ],
            [
                math.exp(-expected_away_rate) * expected_away_rate ** goals
                / math.factorial(goals)
                for goals in range(predictor.MAX_GOALS + 1)
            ],
        )
        expected = predictor._apply_dixon_coles(
            base, expected_home_rate, expected_away_rate,
            predictor.DC_RHO_FOOTBALL,
        )
        self.assertAlmostEqual(matrix[0][0], expected[0][0])
        self.assertAlmostEqual(matrix[1][0], expected[1][0])
        self.assertAlmostEqual(matrix[0][1], expected[0][1])
        self.assertAlmostEqual(sum(map(sum, matrix)), 1.0)

    def test_calculate_ev_returns_none_for_invalid_inputs(self):
        for probability, odds in (
            (None, 2.0),
            (-0.01, 2.0),
            (1.01, 2.0),
            (0.5, None),
            (0.5, 1.0),
        ):
            with self.subTest(probability=probability, odds=odds):
                self.assertIsNone(predictor.calculate_ev(probability, odds))

        verdict, ev = predictor.get_verdict(
            0.5, None, strategy_mode="balanced"
        )
        self.assertIn("НЕДОСТАТОЧНО ДАННЫХ", verdict)
        self.assertIsNone(ev)

    def test_quarter_kelly_stake_is_bounded_and_requires_positive_edge(self):
        self.assertAlmostEqual(
            predictor.recommended_kelly_fraction(0.55, 2.0), 0.025
        )
        self.assertAlmostEqual(
            predictor.recommended_kelly_fraction(0.51, 2.0), 0.005
        )
        self.assertAlmostEqual(
            predictor.recommended_kelly_fraction(0.80, 2.0), 0.05
        )
        self.assertEqual(predictor.recommended_kelly_fraction(0.40, 2.0), 0)
        self.assertEqual(predictor.recommended_kelly_fraction(0.60, None), 0)

    def test_kelly_scales_below_half_percent_and_includes_push_ev(self):
        self.assertAlmostEqual(
            predictor.recommended_kelly_fraction(
                0.502, 2.0, strategy_mode="aggressive"
            ),
            0.002,
        )
        self.assertAlmostEqual(
            predictor.recommended_kelly_fraction(
                0.504, 2.0, strategy_mode="aggressive"
            ),
            0.004,
        )
        push_ev = predictor.calculate_ev(0.5, 2.0, push_probability=0.04)
        self.assertAlmostEqual(push_ev, 0.04)
        self.assertAlmostEqual(
            predictor.recommended_kelly_fraction(
                0.5, 2.0, expected_value=push_ev
            ),
            0.01,
        )

    def test_strategy_presets_control_verdict_thresholds_and_stakes(self):
        self.assertIn(
            "СТАВИТЬ",
            predictor.get_verdict(
                0.525, 2.0, strategy_mode="conservative"
            )[0],
        )
        self.assertIn(
            "ПРОПУСТИТЬ",
            predictor.get_verdict(
                0.524, 2.0, strategy_mode="conservative"
            )[0],
        )
        self.assertIn(
            "СТАВИТЬ",
            predictor.get_verdict(
                0.51, 2.0, strategy_mode="balanced"
            )[0],
        )
        self.assertIn(
            "ПРОПУСТИТЬ",
            predictor.get_verdict(
                0.5, 2.0, strategy_mode="aggressive"
            )[0],
        )

        self.assertAlmostEqual(
            predictor.recommended_kelly_fraction(
                0.55, 2.0, strategy_mode="conservative"
            ),
            0.0125,
        )
        self.assertAlmostEqual(
            predictor.recommended_kelly_fraction(
                0.55, 2.0, strategy_mode="balanced"
            ),
            0.025,
        )
        self.assertAlmostEqual(
            predictor.recommended_kelly_fraction(
                0.55, 2.0, strategy_mode="aggressive"
            ),
            0.05,
        )
        self.assertAlmostEqual(
            predictor.recommended_kelly_fraction(
                0.8, 2.0, strategy_mode="aggressive"
            ),
            0.10,
        )
        self.assertEqual(
            predictor.recommended_kelly_fraction(
                0.55, 2.0, strategy_mode="balanced", expected_value=0.01
            ),
            0.0,
        )

    def test_user_settings_defaults_round_trip_and_validation(self):
        with TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "user_settings.json"
            self.assertEqual(
                predictor.load_user_settings(path),
                predictor.DEFAULT_USER_SETTINGS,
            )

            settings = {
                **predictor.DEFAULT_USER_SETTINGS,
                "deposit": 8500,
                "strategy_mode": "aggressive",
                "min_odds": 1.45,
                "auto_refresh_on_start": True,
                "theme": "light",
                "favorite_matches": [[
                    "football",
                    "2026-12-05T12:00:00+00:00",
                    "chelsea",
                    "liverpool",
                ]],
            }
            predictor.save_user_settings(settings, path)
            self.assertEqual(predictor.load_user_settings(path), settings)

            with self.assertRaises(ValueError):
                predictor.validate_user_settings(
                    {**settings, "strategy_mode": []}
                )
            with self.assertRaises(ValueError):
                predictor.validate_user_settings({
                    **settings,
                    "favorite_matches": [["football", "incomplete"]],
                })
            with self.assertRaisesRegex(ValueError, "ISO-формата"):
                predictor.validate_user_settings({
                    **settings,
                    "favorite_matches": [[
                        "football",
                        "not-a-date",
                        "chelsea",
                        "liverpool",
                    ]],
                })

    def test_no_vig_market_blend_drives_ev_at_offered_odds(self):
        score_matrix = [[0.0] * 7 for _ in range(7)]
        score_matrix[0][0] = 0.1
        score_matrix[0][1] = 0.3
        score_matrix[1][0] = 0.6
        quotes = [
            {
                "market_type": "moneyline",
                "market_line": 0,
                "selection": selection,
                "odds": odds,
                "bookmaker": "Book",
                "bookmaker_key": "book",
                "last_updated_at": None,
            }
            for selection, odds in (
                ("home", 4.0),
                ("draw", 3.5),
                ("away", 2.0),
            )
        ]
        overround = sum(1 / quote["odds"] for quote in quotes)
        market_probability = (1 / quotes[0]["odds"]) / overround

        with patch.object(
            predictor, "get_score_probability_matrix", return_value=score_matrix
        ):
            result = predictor.analyze_match(
                "football", "Chelsea", "Liverpool", quotes
            )[0]

        # Без накопленной истории ансамбль работает в fallback-режиме
        # (0.25 модели + 0.75 рынка), а не в старом 50/50.
        expected_probability = calibration.fallback_probability(
            0.6, market_probability
        )
        self.assertAlmostEqual(result["market_prob"], market_probability)
        self.assertAlmostEqual(result["raw_model_prob"], 0.6)
        self.assertAlmostEqual(result["model_prob"], expected_probability)
        self.assertEqual(
            result["model_version"], predictor.MODEL_VERSION
        )
        self.assertIsNotNone(result["expected_home_score"])
        self.assertIsNotNone(result["expected_away_score"])
        self.assertAlmostEqual(
            result["ev"], expected_probability * quotes[0]["odds"] - 1
        )

    def test_market_blend_preserves_push_probability(self):
        score_matrix = [[0.0] * 7 for _ in range(7)]
        score_matrix[0][0] = 0.2
        score_matrix[1][0] = 0.3
        score_matrix[1][1] = 0.5
        quotes = [
            {
                "market_type": "total",
                "market_line": 1,
                "selection": selection,
                "odds": 1.9,
                "bookmaker": "Book",
                "bookmaker_key": "book",
                "last_updated_at": None,
            }
            for selection in ("over", "under")
        ]

        with patch.object(
            predictor, "get_score_probability_matrix", return_value=score_matrix
        ):
            result = predictor.analyze_match(
                "football", "Chelsea", "Liverpool", quotes
            )[0]

        self.assertAlmostEqual(result["push_prob"], 0.3)
        self.assertAlmostEqual(result["market_prob"], 0.5)
        # Fallback-ансамбль: 0.25/0.75 по условным вероятностям,
        # затем восстановление поверх массы возврата (push 0.3).
        conditional_model = 0.5 / (1 - 0.3)
        self.assertAlmostEqual(
            result["model_prob"],
            calibration.fallback_probability(conditional_model, 0.5)
            * (1 - 0.3),
        )

    def test_analyze_match_resolves_strategy_once_for_all_quotes(self):
        score_matrix = [[0.0] * 7 for _ in range(7)]
        score_matrix[0][0] = 0.1
        score_matrix[0][1] = 0.3
        score_matrix[1][0] = 0.6
        quotes = [
            {
                "market_type": "moneyline",
                "market_line": 0,
                "selection": selection,
                "odds": odds,
                "bookmaker": "Book",
                "bookmaker_key": "book",
                "last_updated_at": None,
            }
            for selection, odds in (
                ("home", 4.0),
                ("draw", 3.5),
                ("away", 2.0),
            )
        ]

        with (
            patch.object(
                predictor, "get_score_probability_matrix",
                return_value=score_matrix,
            ) as get_score_matrix,
            patch.object(
                predictor,
                "load_user_settings",
                return_value=predictor.DEFAULT_USER_SETTINGS,
            ) as load_settings,
            patch.object(
                predictor,
                "recommended_kelly_fraction",
                wraps=predictor.recommended_kelly_fraction,
            ) as calculate_kelly,
        ):
            results = predictor.analyze_match(
                "football", "Chelsea", "Liverpool", quotes
            )

        load_settings.assert_called_once_with()
        get_score_matrix.assert_called_once_with(
            "football", "Chelsea", "Liverpool", None
        )
        self.assertEqual(len(results), 3)
        self.assertTrue(all("recommended_fraction" in row for row in results))
        self.assertEqual(calculate_kelly.call_count, 3)
        self.assertTrue(all(
            call.kwargs["strategy_mode"] == "balanced"
            for call in calculate_kelly.call_args_list
        ))

    def test_match_analysis_summary_covers_scenario_line_and_model(self):
        markets = [{
            "outcome": "Победа хозяев",
            "raw_model_prob": 0.62,
            "model_prob": 0.58,
            "market_prob": 0.45,
            "odds": 2.2,
        }]
        with patch.object(
            predictor, "get_team_goal_stats", return_value=self.goal_stats
        ):
            summary = predictor.generate_match_analysis_summary(
                "football",
                "Chelsea",
                "Liverpool",
                1.8,
                1.1,
                markets,
                league_name="Premier League",
            )

        self.assertIn("Сценарий игры и темп", summary)
        self.assertIn("Сила атаки к среднему лиги", summary)
        self.assertIn("Сравнение с линией букмекера", summary)
        self.assertIn("+17.0 п.п.", summary)
        self.assertIn("Главное предположение модели", summary)

    def test_ufc_analysis_summary_uses_records_and_fighter_probability(self):
        summary = predictor.generate_match_analysis_summary(
            "ufc",
            "Fighter One",
            "Fighter Two",
            None,
            None,
            [{
                "outcome": "Fighter One wins",
                "selection": "home",
                "model_prob": 0.68,
                "odds": 1.8,
                "market_prob": 0.55,
            }],
            home_record="12-2",
            away_record="9-4",
        )

        self.assertIn("12-2", summary)
        self.assertIn("9-4", summary)
        self.assertIn("68.0%", summary)
        self.assertIn("сравнение с линией букмекера", summary.lower())

    def test_basketball_model_uses_normal_score_distributions(self):
        stats = [
            {
                "team_role": "home_team",
                "venue": "home",
                "match_count": 8,
                "goals_for_avg": 116.0,
                "goals_against_avg": 109.0,
                "goals_for_stddev": 11.0,
            },
            {
                "team_role": "home_team",
                "venue": "away",
                "match_count": 0,
                "goals_for_avg": None,
                "goals_against_avg": None,
            },
            {
                "team_role": "away_team",
                "venue": "home",
                "match_count": 0,
                "goals_for_avg": None,
                "goals_against_avg": None,
            },
            {
                "team_role": "away_team",
                "venue": "away",
                "match_count": 8,
                "goals_for_avg": 108.0,
                "goals_against_avg": 114.0,
                "goals_for_stddev": 10.0,
            },
        ]
        for row in stats:
            row.update(
                league_home_avg=112.0,
                league_away_avg=110.0,
                league_home_stddev=12.0,
                league_away_stddev=11.0,
            )

        with patch.object(predictor, "get_team_goal_stats", return_value=stats):
            matrix = predictor.get_score_probability_matrix(
                "basketball", "Boston Celtics", "New York Knicks", "NBA"
            )

        self.assertIsNotNone(matrix)
        self.assertGreater(len(matrix), 100)
        self.assertAlmostEqual(sum(map(sum, matrix)), 1.0)
        self.assertAlmostEqual(
            sum(score * sum(row) for score, row in enumerate(matrix)),
            113.8,
            delta=1.0,
        )

    def test_generated_football_markets_include_team_totals_and_btts(self):
        matrix = [
            [0.1, 0.2, 0.0],
            [0.15, 0.25, 0.1],
            [0.05, 0.1, 0.05],
        ]
        with patch.object(
            predictor, "get_score_probability_matrix", return_value=matrix
        ):
            markets = predictor.generate_markets(
                "football", "Chelsea", "Liverpool", "Англия. Премьер-лига"
            )

        outcomes = {market["outcome"] for market in markets}
        self.assertIn("Голы Челси: больше 0.5 (ИТБ1 0.5)", outcomes)
        self.assertIn("Голы Челси: больше 1.5 (ИТБ1 1.5)", outcomes)
        self.assertIn("Голы Ливерпуль: больше 0.5 (ИТБ2 0.5)", outcomes)
        self.assertIn("Голы Ливерпуль: больше 1.5 (ИТБ2 1.5)", outcomes)
        self.assertIn("Обе забьют: Да", outcomes)
        self.assertIn("Обе забьют: Нет", outcomes)
        self.assertTrue(all(0 <= market["model_prob"] <= 1 for market in markets))

    def test_correct_score_market_prices_exact_scorelines(self):
        matrix = [
            [0.1, 0.2, 0.0],
            [0.15, 0.25, 0.1],
            [0.05, 0.1, 0.05],
        ]

        def probability(selection):
            return predictor._market_probabilities(
                matrix,
                {
                    "market_type": "correct_score",
                    "market_line": 0,
                    "selection": selection,
                },
                "football",
            )

        self.assertEqual(probability("1:1"), (0.25, 0.0))
        self.assertEqual(probability("0:1"), (0.2, 0.0))
        # A zero cell and a scoreline beyond the model grid both price
        # as impossible by design.
        self.assertEqual(probability("0:2"), (0.0, 0.0))
        self.assertEqual(probability("9:0"), (0.0, 0.0))
        self.assertIsNone(probability("не счёт"))
        self.assertIsNone(probability("1:"))

    def test_correct_score_label_and_filter_group(self):
        self.assertEqual(
            predictor._outcome_label(
                "correct_score", "2:1", 0, "Chelsea", "Liverpool"
            ),
            "Точный счёт: 2:1",
        )
        self.assertIn(
            "correct_score",
            filters.MARKET_TYPES_BY_FILTER["Исходы и форы"],
        )

    def test_generated_football_markets_include_top_correct_scores(self):
        matrix = [
            [0.1, 0.2, 0.0],
            [0.15, 0.25, 0.1],
            [0.05, 0.1, 0.05],
        ]
        with patch.object(
            predictor, "get_score_probability_matrix", return_value=matrix
        ):
            markets = predictor.generate_markets(
                "football", "Chelsea", "Liverpool", "Англия. Премьер-лига"
            )

        correct_scores = {
            market["selection"]: market["model_prob"]
            for market in markets
            if market["market_type"] == "correct_score"
        }
        self.assertEqual(len(correct_scores), 5)
        self.assertEqual(correct_scores["1:1"], 0.25)
        self.assertEqual(correct_scores["0:1"], 0.2)
        self.assertEqual(correct_scores["1:0"], 0.15)
        # Ties break toward the lower score; zero cells are never priced.
        self.assertEqual(correct_scores["0:0"], 0.1)
        self.assertEqual(correct_scores["1:2"], 0.1)
        self.assertNotIn("2:0", correct_scores)
        self.assertNotIn("2:1", correct_scores)
        self.assertNotIn("2:2", correct_scores)
        self.assertLessEqual(sum(correct_scores.values()), 1.0)

    def test_hockey_does_not_generate_trivial_half_goal_team_overs(self):
        matrix = [[0.0] * 4 for _ in range(4)]
        matrix[2][1] = 1.0
        with patch.object(
            predictor, "get_score_probability_matrix", return_value=matrix
        ):
            markets = predictor.generate_markets(
                "hockey", "Boston Bruins", "New York Rangers", "NHL"
            )

        half_goal_overs = {
            (market["selection"], market["market_line"])
            for market in markets
            if market["market_type"] == "team_total"
            and market["market_line"] == 0.5
            and market["selection"].endswith("_over")
        }
        self.assertEqual(half_goal_overs, set())
        self.assertTrue(any(
            market["outcome"] == "Шайбы Бостон Брюинз: больше 1.5 (ИТБ1 1.5)"
            for market in markets
        ))

    def test_ufc_probability_blends_stats_with_two_way_no_vig_line(self):
        with patch.object(
            predictor,
            "get_team_win_stats",
            return_value={
                "fighter a": {"wins": 9, "match_count": 10},
                "fighter b": {"wins": 5, "match_count": 10},
            },
        ):
            results = predictor.analyze_match(
                "ufc",
                "Fighter A",
                "Fighter B",
                [
                    {
                        "market_type": "moneyline",
                        "market_line": 0,
                        "selection": "home",
                        "odds": 1.8,
                        "bookmaker": "Book",
                    },
                    {
                        "market_type": "moneyline",
                        "market_line": 0,
                        "selection": "away",
                        "odds": 2.1,
                        "bookmaker": "Book",
                    },
                ],
            )

        self.assertAlmostEqual(results[0]["raw_model_prob"], 0.6)
        self.assertAlmostEqual(results[0]["market_prob"], (1 / 1.8) / (1 / 1.8 + 1 / 2.1))
        self.assertAlmostEqual(
            results[0]["model_prob"] + results[1]["model_prob"], 1.0
        )

    def test_ufc_generated_market_can_use_espn_fighter_records(self):
        with patch.object(
            predictor,
            "get_team_win_stats",
            side_effect=AssertionError("ESPN career records should be used"),
        ):
            markets = predictor.generate_markets(
                "ufc",
                "Fighter A",
                "Fighter B",
                "UFC",
                "9-1-0",
                "4-2-1",
            )

        self.assertEqual(len(markets), 2)
        self.assertAlmostEqual(
            markets[0]["model_prob"] + markets[1]["model_prob"], 1.0
        )

    def test_hockey_draw_quote_has_no_model_price(self):
        score_matrix = [[0.0] * 3 for _ in range(3)]
        score_matrix[0][0] = 0.2  # draw
        score_matrix[0][1] = 0.3
        score_matrix[1][0] = 0.5
        quotes = [
            {
                "market_type": "moneyline",
                "market_line": 0,
                "selection": "draw",
                "odds": 4.5,
                "bookmaker": "Book",
            },
            {
                "market_type": "moneyline",
                "market_line": 0,
                "selection": "home",
                "odds": 2.0,
                "bookmaker": "Book",
            },
            {
                "market_type": "moneyline",
                "market_line": 0,
                "selection": "away",
                "odds": 2.0,
                "bookmaker": "Book",
            },
        ]

        with patch.object(
            predictor, "get_score_probability_matrix", return_value=score_matrix
        ):
            results = predictor.analyze_match(
                "hockey", "Home", "Away", quotes
            )

        # The draw quote is dropped instead of being priced with a
        # fabricated probability; overtime splits the draw evenly.
        self.assertEqual(
            [result["selection"] for result in results], ["home", "away"]
        )
        self.assertAlmostEqual(results[0]["raw_model_prob"], 0.6)
        self.assertAlmostEqual(results[1]["raw_model_prob"], 0.4)

    def test_ufc_draw_quote_is_not_priced_with_fighter_probability(self):
        with patch.object(predictor, "get_team_win_stats", return_value={}):
            results = predictor.analyze_match(
                "ufc",
                "Fighter A",
                "Fighter B",
                [
                    {
                        "market_type": "moneyline",
                        "market_line": 0,
                        "selection": "draw",
                        "odds": 50.0,
                        "bookmaker": "Book",
                    },
                ],
            )

        self.assertEqual(len(results), 1)
        self.assertIsNone(results[0]["model_prob"])
        self.assertIn("НЕДОСТАТОЧНО ДАННЫХ", results[0]["verdict"])


class ESPNCollectorTests(unittest.TestCase):
    def test_shared_client_requests_single_days_and_retries_http_errors(self):
        response = Mock(status_code=200)
        response.json.return_value = {"events": []}
        rate_limited = Mock(status_code=429)
        server_error = Mock(status_code=503)
        session = Mock()
        session.get.side_effect = [rate_limited, server_error, response]
        start = datetime(2026, 12, 5).date()
        with (
            patch.object(
                odds_collector.requests, "Session", return_value=session
            ) as session_factory,
            patch.object(espn_client.time, "sleep") as sleep,
        ):
            events = espn_client.fetch_events(
                "hockey/nhl", start, start
            )

        self.assertEqual(events, [])
        self.assertEqual(session.get.call_count, 3)
        self.assertEqual(
            session.get.call_args.kwargs["params"]["dates"],
            "20261205",
        )
        session_factory.assert_called_once_with()
        session.close.assert_called_once_with()
        # The global request throttle may add short spacing sleeps;
        # only the exponential backoff pauses exceed 0.2 seconds.
        self.assertEqual(
            [
                call.args[0] for call in sleep.call_args_list
                if call.args[0] > 0.2
            ],
            [0.5, 1.0],
        )

    def test_multi_day_range_fetches_one_day_at_a_time(self):
        def make_response(event_ids):
            response = Mock(status_code=200)
            response.json.return_value = {
                "events": [{"id": event_id} for event_id in event_ids]
            }
            return response

        rejected = Mock(status_code=400)
        session = Mock()
        # Day 1: OK, day 2: ESPN rejects the date, day 3: OK.
        session.get.side_effect = [
            make_response(["a", "b"]),
            rejected,
            make_response(["c"]),
        ]
        start = datetime(2026, 12, 5).date()
        end = datetime(2026, 12, 7).date()
        with (
            patch.object(espn_client.requests, "Session", return_value=session),
            patch.object(espn_client.logger, "info") as log_info,
        ):
            events = espn_client.fetch_events("hockey/nhl", start, end)

        self.assertEqual(
            [event["id"] for event in events], ["a", "b", "c"]
        )
        requested_days = [
            call.kwargs["params"]["dates"]
            for call in session.get.call_args_list
        ]
        self.assertEqual(requested_days, ["20261205", "20261206", "20261207"])
        self.assertEqual(log_info.call_count, 1)
        session.close.assert_called_once_with()

    def test_fetch_events_warns_when_response_reaches_limit(self):
        response = Mock(status_code=200)
        response.json.return_value = {"events": [{"id": "1"}, {"id": "2"}]}
        session = Mock()
        session.get.return_value = response
        start = datetime(2026, 12, 5).date()

        with patch.object(espn_client.logger, "warning") as warning:
            events = espn_client.fetch_events(
                "hockey/nhl", start, session=session, limit=2
            )

        self.assertEqual(len(events), 2)
        warning.assert_called_once()
        self.assertIn("may be truncated", warning.call_args.args[0])

    def test_fetch_events_retries_http_403_antibot_before_failing(self):
        forbidden = Mock(status_code=403)
        session = Mock()
        session.get.return_value = forbidden
        start = datetime(2026, 12, 5).date()

        with patch.object(espn_client.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "403"):
                espn_client.fetch_events(
                    "hockey/nhl", start, session=session
                )

        self.assertEqual(session.get.call_count, espn_client._MAX_ATTEMPTS)
        sleep.assert_called()

    def test_multi_day_range_reports_failed_days_to_the_caller(self):
        def make_response(event_ids):
            response = Mock(status_code=200)
            response.json.return_value = {
                "events": [{"id": event_id} for event_id in event_ids]
            }
            return response

        forbidden = Mock(status_code=403)
        session = Mock()
        # Day 1: OK, day 2: antibot blocks every attempt, day 3: OK.
        session.get.side_effect = [
            make_response(["a"]),
            forbidden,
            forbidden,
            forbidden,
            forbidden,
            make_response(["c"]),
        ]
        start = datetime(2026, 12, 5).date()
        end = datetime(2026, 12, 7).date()
        failed_days = []

        with (
            patch.object(
                espn_client.requests, "Session", return_value=session
            ),
            patch.object(espn_client.time, "sleep"),
        ):
            events = espn_client.fetch_events(
                "hockey/nhl", start, end, failed_days=failed_days
            )

        self.assertEqual([event["id"] for event in events], ["a", "c"])
        self.assertEqual(failed_days, [datetime(2026, 12, 6).date()])

    def test_fetch_events_honors_retry_after_header_on_rate_limit(self):
        response = Mock(status_code=200)
        response.json.return_value = {"events": []}
        rate_limited = Mock(status_code=429)
        rate_limited.headers = {"Retry-After": "7"}
        session = Mock()
        session.get.side_effect = [rate_limited, response]
        start = datetime(2026, 12, 5).date()

        with patch.object(espn_client.time, "sleep") as sleep:
            espn_client.fetch_events("hockey/nhl", start, session=session)

        delays = [call.args[0] for call in sleep.call_args_list]
        self.assertIn(7.0, delays)
        self.assertNotIn(0.5, delays)
        self.assertEqual(session.get.call_count, 2)

    def test_fetch_events_sends_browser_headers_on_the_session(self):
        response = Mock(status_code=200)
        response.json.return_value = {"events": []}
        session = Mock()
        session.headers = {}
        session.get.return_value = response
        start = datetime(2026, 12, 5).date()

        espn_client.fetch_events("hockey/nhl", start, session=session)

        self.assertEqual(
            session.headers.get("User-Agent"),
            espn_client.DEFAULT_HEADERS["User-Agent"],
        )
        self.assertEqual(
            session.headers.get("Accept"),
            espn_client.DEFAULT_HEADERS["Accept"],
        )

    def test_ufc_completed_draw_is_saved_with_zero_zero_score(self):
        event = {
            "date": "2026-12-05T20:00:00Z",
            "status": {"type": {"completed": True}},
        }
        competition = {
            "competitors": [
                {"order": 1, "athlete": {"displayName": "Fighter A"}},
                {"order": 2, "athlete": {"displayName": "Fighter B"}},
            ],
        }

        result = data_collector._parse_completed_competition(
            event, competition, "mma/ufc"
        )

        self.assertIsNotNone(result)
        self.assertEqual(result[4:7], (0, 0, "draw"))

    def test_history_collection_filters_nhl_and_nba_preseason(self):
        def event(event_id, league, season_type):
            return {
                "id": event_id,
                "date": "2026-01-15T20:00:00Z",
                "season": {"type": season_type},
                "competitions": [{
                    "status": {"type": {"completed": True}},
                    "competitors": [
                        {
                            "homeAway": "home",
                            "team": {"displayName": "Home " + league},
                            "score": "2",
                        },
                        {
                            "homeAway": "away",
                            "team": {"displayName": "Away " + league},
                            "score": "1",
                        },
                    ],
                }],
            }

        for league in ("hockey/nhl", "basketball/nba"):
            with self.subTest(league=league), patch.object(
                data_collector,
                "fetch_events",
                return_value=[
                    event("preseason", league, 1),
                    event("regular", league, 2),
                ],
            ):
                results = data_collector._completed_results_for_range(
                    league,
                    datetime(2026, 1, 1).date(),
                    datetime(2026, 12, 31).date(),
                    Mock(),
                )

            self.assertEqual(len(results), 1)
            self.assertEqual(results[0][2], "Home " + league)

    def test_upcoming_odds_requests_run_on_eight_workers(self):
        barrier = Barrier(8)

        def fake_fetch(league, start_date, session=None, end_date=None,
                       failed_days=None):
            if (
                not league or start_date is None or end_date is None
                or session is None
            ):
                raise AssertionError("Worker must receive request context.")
            try:
                barrier.wait(timeout=5)
            except BrokenBarrierError:
                # Trailing leagues cannot join the round-trip barrier:
                # the pool has more leagues than worker threads.
                pass
            return []

        with (
            patch.object(odds_collector, "_fetch_events", side_effect=fake_fetch),
            patch.object(
                odds_collector,
                # The supplemental tennis feed opens its own session;
                # this test counts only the ESPN worker sessions.
                "fetch_sofa_tennis_events",
                return_value=[],
            ),
            patch.object(
                odds_collector.tennis_provider,
                "fetch_tennis_explorer_matches",
                return_value=[],
            ),
            patch.object(
                odds_collector.tennis_provider,
                # Резервный источник v6.2.0 открывает свою сессию;
                # тест считает только ESPN-воркеры.
                "fetch_betexplorer_tennis",
                return_value=[],
            ),
            patch.object(
                odds_collector.requests,
                "Session",
                return_value=Mock(),
            ) as session_factory,
            patch.object(odds_collector, "save_current_matches"),
            patch.object(odds_collector, "save_current_odds", return_value=0),
            patch.object(odds_collector, "prune_stale_data"),
            patch("builtins.print"),
        ):
            self.assertEqual(
                odds_collector.fetch_and_save_upcoming_odds(days_ahead=1), 0
            )

        # The barrier round-trip requires eight concurrent workers, and
        # each of them opens its own thread-local session. Tennis
        # Explorer пробуется вне этого пула и здесь отключён.
        self.assertEqual(session_factory.call_count, 8)

    def test_upcoming_fetch_uses_one_inclusive_date_range_per_league(self):
        fetch = Mock(return_value=[])
        with (
            patch.object(odds_collector, "_fetch_events", fetch),
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(odds_collector, "save_current_matches"),
            patch.object(odds_collector, "save_current_odds", return_value=0),
            patch.object(odds_collector, "prune_stale_data"),
        ):
            odds_collector.fetch_and_save_upcoming_odds(
                days_ahead=5, league="hockey/nhl"
            )

        fetch.assert_called_once()
        league, start, _session, end = fetch.call_args.args
        self.assertEqual(league, "hockey/nhl")
        self.assertEqual(end - start, timedelta(days=5))

    def test_upcoming_tennis_fetch_probes_two_days_not_thirty(self):
        # ESPN не отдаёт теннисные матчи с участниками: расписание тянет
        # Tennis Explorer, поэтому от ESPN достаточно проверочного окна
        # сегодня/завтра вместо 31 посуточного запроса.
        fetch = Mock(return_value=[])
        with (
            patch.object(odds_collector, "_fetch_events", fetch),
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(odds_collector, "save_current_matches"),
            patch.object(odds_collector, "save_current_odds", return_value=0),
            patch.object(odds_collector, "prune_stale_data"),
        ):
            odds_collector.fetch_and_save_upcoming_odds(
                days_ahead=5, league="tennis/atp"
            )

        fetch.assert_called_once()
        league, start, _session, end = fetch.call_args.args
        self.assertEqual(league, "tennis/atp")
        self.assertEqual(end - start, timedelta(days=1))

    def test_upcoming_fetch_defaults_to_a_fourteen_day_window(self):
        fetch = Mock(return_value=[])
        with (
            patch.object(odds_collector, "_fetch_events", fetch),
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(odds_collector, "save_current_matches"),
            patch.object(odds_collector, "save_current_odds", return_value=0),
            patch.object(odds_collector, "prune_stale_data"),
        ):
            # No explicit window: non-tennis sports collect two weeks, so
            # one refresh does not stretch to ~250 throttled ESPN requests;
            # tennis keeps its own 30-day floor (tested separately).
            odds_collector.fetch_and_save_upcoming_odds(league="hockey/nhl")

        fetch.assert_called_once()
        _league, start, _session, end = fetch.call_args.args
        self.assertEqual(end - start, timedelta(days=14))

    def test_history_collection_requests_run_on_eight_workers(self):
        barrier = Barrier(8)

        def fake_parse(league, range_start, today, session,
                       failed_days=None):
            if (
                not league
                or range_start > today
                or session is None
            ):
                raise AssertionError("Worker must receive valid season context.")
            try:
                barrier.wait(timeout=5)
            except BrokenBarrierError:
                # Trailing leagues cannot join the round-trip barrier:
                # the pool has more leagues than worker threads.
                pass
            return []

        with (
            patch.object(
                data_collector,
                "_completed_results_for_range",
                side_effect=fake_parse,
            ),
            patch.object(
                data_collector.requests, "Session", return_value=Mock()
            ) as session_factory,
            patch.object(
                data_collector, "get_last_collected_dates", return_value={}
            ),
            patch.object(data_collector, "set_collected_through"),
            patch.object(data_collector, "add_match_results", return_value=0),
            patch("builtins.print"),
        ):
            self.assertEqual(
                data_collector.fetch_and_save_football_history(), 0
            )

        # The barrier round-trip requires eight concurrent workers, and
        # each of them opens its own thread-local session.
        self.assertEqual(session_factory.call_count, 8)

    def test_a_failed_upcoming_league_is_surfaced_after_saving_others(self):
        def fake_fetch(league, start_date, session=None, end_date=None,
                       failed_days=None):
            if league == "hockey/nhl":
                raise RuntimeError("temporary league failure")
            return []

        with (
            patch.object(odds_collector, "_fetch_events", side_effect=fake_fetch),
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(
                odds_collector, "save_current_matches"
            ) as save_matches,
            patch.object(odds_collector, "save_current_odds", return_value=0),
            patch.object(odds_collector, "prune_stale_data"),
            patch.object(odds_collector.logger, "exception") as log_exception,
        ):
            with self.assertRaisesRegex(RuntimeError, "не полностью"):
                odds_collector.fetch_and_save_upcoming_odds()

        # Other leagues' schedule is still persisted before the error
        # is surfaced.
        log_exception.assert_called_once()
        save_matches.assert_called_once_with([])

    def test_failed_espn_days_make_upcoming_odds_incomplete(self):
        def fake_fetch(league, start_date, session=None, end_date=None,
                       failed_days=None):
            if league == "hockey/nhl" and failed_days is not None:
                failed_days.append(start_date)
            return []

        with (
            patch.object(odds_collector, "_fetch_events", side_effect=fake_fetch),
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(odds_collector, "save_current_matches"),
            patch.object(odds_collector, "save_current_odds", return_value=0),
            patch.object(odds_collector, "prune_stale_data"),
        ):
            with self.assertRaisesRegex(RuntimeError, "hockey/nhl"):
                odds_collector.fetch_and_save_upcoming_odds()

    def test_a_failed_history_league_does_not_abort_other_leagues(self):
        def fake_parse(league, season_start, today, session,
                       failed_days=None):
            if league == "hockey/nhl":
                raise RuntimeError("temporary league failure")
            return [
                (
                    "football", datetime(2026, 12, 1, tzinfo=timezone.utc),
                    "Home", "Away", 2, 1, "home", league,
                ),
            ]

        with (
            patch.object(
                data_collector,
                "_completed_results_for_range",
                side_effect=fake_parse,
            ),
            patch.object(
                data_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(
                data_collector, "get_last_collected_dates", return_value={}
            ),
            patch.object(
                data_collector, "set_collected_through"
            ) as set_progress,
            patch.object(
                data_collector, "add_match_results", return_value=0
            ) as add_results,
            patch.object(data_collector.logger, "exception") as log_exception,
        ):
            with self.assertRaisesRegex(RuntimeError, "не полностью"):
                data_collector.fetch_and_save_football_history()

        # Other leagues' results are still persisted before the error
        # is surfaced, and fully collected leagues advance the marker.
        log_exception.assert_called_once()
        self.assertTrue(add_results.call_args.args[0])
        self.assertEqual(
            set_progress.call_count, len(data_collector.ESPN_LEAGUES) - 1
        )

    def test_failed_espn_days_make_history_collection_incomplete(self):
        def fake_fetch(league, start_date, end_date, session,
                       failed_days=None):
            if league == "hockey/nhl" and failed_days is not None:
                failed_days.append(start_date)
            return []

        with (
            patch.object(
                data_collector, "fetch_events", side_effect=fake_fetch
            ),
            patch.object(data_collector.requests, "Session", return_value=Mock()),
            patch.object(
                data_collector, "get_last_collected_dates", return_value={}
            ),
            patch.object(
                data_collector, "set_collected_through"
            ) as set_progress,
            patch.object(
                data_collector, "add_match_results", return_value=0
            ) as add_results,
        ):
            with self.assertRaisesRegex(RuntimeError, "hockey/nhl"):
                data_collector.fetch_and_save_football_history()

        add_results.assert_called_once()
        # A league with failed days must not advance its marker.
        advanced = {call.args[0] for call in set_progress.call_args_list}
        self.assertNotIn("hockey/nhl", advanced)

    def test_history_collection_is_incremental_after_full_sweep(self):
        captured_ranges = []

        def fake_parse(league, range_start, today, session,
                       failed_days=None):
            captured_ranges.append((league, range_start))
            return []

        last_collected = datetime.now(timezone.utc).date() - timedelta(days=10)
        progress = {
            "soccer/eng.1": last_collected,
            # Stale marker from a previous season: full sweep again.
            "hockey/nhl": datetime(2020, 1, 1).date(),
        }

        with (
            patch.object(
                data_collector,
                "_completed_results_for_range",
                side_effect=fake_parse,
            ),
            patch.object(
                data_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(
                data_collector,
                "get_last_collected_dates",
                return_value=progress,
            ),
            patch.object(data_collector, "set_collected_through") as set_progress,
            patch.object(data_collector, "add_match_results", return_value=0),
        ):
            self.assertEqual(
                data_collector.fetch_and_save_football_history(), 0
            )

        by_league = dict(captured_ranges)
        # Incremental league resumes with the overlap window.
        self.assertEqual(
            by_league["soccer/eng.1"],
            last_collected - timedelta(
                days=data_collector.HISTORY_OVERLAP_DAYS
            ),
        )
        # Stale marker falls back to a full season sweep.
        self.assertEqual(
            by_league["hockey/nhl"],
            data_collector._season_start_for_sport(
                data_collector.ESPN_LEAGUES["hockey/nhl"]["sport"]
            ),
        )
        self.assertEqual(
            set_progress.call_count, len(data_collector.ESPN_LEAGUES)
        )

    def test_completed_leagues_advance_marker_but_failed_ones_do_not(self):
        def fake_parse(league, range_start, today, session,
                       failed_days=None):
            if league == "hockey/nhl" and failed_days is not None:
                failed_days.append(range_start)
            return []

        with (
            patch.object(
                data_collector,
                "_completed_results_for_range",
                side_effect=fake_parse,
            ),
            patch.object(
                data_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(
                data_collector, "get_last_collected_dates", return_value={}
            ),
            patch.object(data_collector, "set_collected_through") as set_progress,
            patch.object(data_collector, "add_match_results", return_value=0),
        ):
            # The failed league makes the whole run incomplete, but only
            # after the healthy leagues have been persisted.
            with self.assertRaisesRegex(RuntimeError, "не полностью"):
                data_collector.fetch_and_save_football_history()

        advanced = {
            call.args[0] for call in set_progress.call_args_list
        }
        self.assertNotIn("hockey/nhl", advanced)
        self.assertIn("soccer/eng.1", advanced)

    def test_schedule_and_odds_skip_tbd_participants(self):
        event = {
            "id": "event-tbd",
            "date": "2026-12-05T20:00:00Z",
            "competitions": [{
                "id": "game-tbd",
                "competitors": [
                    {
                        "homeAway": "home",
                        "team": {"displayName": " tBd "},
                    },
                    {
                        "homeAway": "away",
                        "team": {"displayName": "Boston Bruins"},
                    },
                ],
            }],
            "odds": [{
                "provider": {"id": "book", "displayName": "Book"},
                "moneyline": {
                    "home": {"odds": 2.0},
                    "away": {"odds": 2.0},
                },
            }],
        }
        refreshed_at = datetime(2026, 12, 4, tzinfo=timezone.utc)

        self.assertEqual(
            odds_collector._build_schedule_rows(
                [event], refreshed_at, "hockey/nhl"
            ),
            [],
        )
        self.assertEqual(
            odds_collector._build_odds_rows(
                [event], refreshed_at, "hockey/nhl"
            ),
            [],
        )
        self.assertIsNone(
            data_collector._parse_completed_competition(
                {
                    **event,
                    "status": {"type": {"completed": True}},
                },
                event["competitions"][0],
                "hockey/nhl",
            )
        )

    def test_hockey_odds_rows_keep_sport_and_league_name(self):
        rows = odds_collector._build_odds_rows(
            [
                {
                    "id": "event-1",
                    "date": "2026-12-05T20:00:00Z",
                    "competitions": [
                        {
                            "id": "game-1",
                            "competitors": [
                                {
                                    "homeAway": "home",
                                    "team": {"displayName": "Boston Bruins"},
                                },
                                {
                                    "homeAway": "away",
                                    "team": {"displayName": "New York Rangers"},
                                },
                            ],
                        }
                    ],
                    "odds": [
                        {
                            "provider": {"id": "book-1", "name": "Book"},
                            "moneyline": {
                                "home": {"close": {"odds": "-120"}},
                                "away": {"close": {"odds": "+110"}},
                            },
                        }
                    ],
                }
            ],
            datetime(2026, 12, 4, tzinfo=timezone.utc),
            "hockey/nhl",
        )

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1], "hockey")
        self.assertEqual(rows[0][-1], "NHL")
        self.assertEqual(rows[0][0], "game-1")

    def test_nhl_fallback_keeps_lines_without_fabricated_prices(self):
        quotes = odds_collector._market_quotes(
            {
                "details": "NYR -145",
                "overUnder": 5.5,
                "spread": "BOS -4.5",
            },
            sport="hockey",
            home_abbreviation="BOS",
            away_abbreviation="NYR",
        )

        self.assertIn(("moneyline", 0.0, "away", 1 + 100 / 145), quotes)
        self.assertFalse(any(
            quote[0] == "moneyline" and quote[2] == "home"
            for quote in quotes
        ))
        self.assertIn(("total", 5.5, "over", None), quotes)
        self.assertIn(("total", 5.5, "under", None), quotes)
        self.assertIn(("spread", -4.5, "home", None), quotes)
        self.assertIn(("spread", 4.5, "away", None), quotes)

    def test_nba_fallback_uses_spread_and_total_without_fake_prices(self):
        quotes = odds_collector._market_quotes(
            {
                "details": "BOS -4.5",
                "overUnder": "221.5",
            },
            sport="basketball",
            home_abbreviation="BOS",
            away_abbreviation="NYK",
        )

        self.assertIn(("spread", -4.5, "home", None), quotes)
        self.assertIn(("spread", 4.5, "away", None), quotes)
        self.assertIn(("total", 221.5, "over", None), quotes)
        self.assertIn(("total", 221.5, "under", None), quotes)

    def test_nhl_event_fallback_keeps_bookmaker_and_converted_odds(self):
        events = [{
            "id": "event-2",
            "date": "2026-12-05T20:00:00Z",
            "competitions": [{
                "id": "game-2",
                "competitors": [
                    {
                        "homeAway": "home",
                        "team": {
                            "displayName": "Boston Bruins",
                            "abbreviation": "BOS",
                        },
                    },
                    {
                        "homeAway": "away",
                        "team": {
                            "displayName": "New York Rangers",
                            "abbreviation": "NYR",
                        },
                    },
                ],
            }],
            "odds": [{
                "provider": {"id": "book-2", "displayName": "ESPN Book"},
                "details": "NYR -145",
                "overUnder": 5.5,
                "spread": "BOS -4.5",
            }],
        }]

        rows = odds_collector._build_odds_rows(
            events,
            datetime(2026, 12, 4, tzinfo=timezone.utc),
            "hockey/nhl",
        )

        away_moneyline = next(
            row for row in rows
            if row[7:10] == ("moneyline", 0.0, "away")
        )
        self.assertEqual(away_moneyline[6], "ESPN Book")
        self.assertAlmostEqual(away_moneyline[10], 1 + 100 / 145)
        self.assertTrue(any(
            row[7:10] == ("spread", -4.5, "home")
            and row[10] is None
            for row in rows
        ))
        fallback_moneyline = [
            {
                "market_type": row[7],
                "market_line": row[8],
                "selection": row[9],
                "odds": row[10],
                "bookmaker": row[6],
            }
            for row in rows
            if row[7] == "moneyline"
        ]
        with patch.object(
            predictor,
            "get_score_probability_matrix",
            return_value=[[0.0, 0.2], [0.8, 0.0]],
        ):
            analyzed = predictor.analyze_match(
                "hockey",
                "Boston Bruins",
                "New York Rangers",
                fallback_moneyline,
                league_name="NHL",
            )
        self.assertAlmostEqual(analyzed[0]["odds"], 1 + 100 / 145)
        self.assertLess(analyzed[0]["ev"], 0)
        self.assertNotIn("СТАВИТЬ", analyzed[0]["verdict"])

        unpriced_quotes = [
            {
                "market_type": row[7],
                "market_line": row[8],
                "selection": row[9],
                "odds": row[10],
                "bookmaker": row[6],
                "bookmaker_key": row[5],
                "last_updated_at": row[11],
            }
            for row in rows
            if row[10] is None
        ]
        with patch.object(
            predictor,
            "get_score_probability_matrix",
            return_value=[[0.0, 0.2], [0.8, 0.0]],
        ):
            unpriced_results = predictor.analyze_match(
                "hockey",
                "Boston Bruins",
                "New York Rangers",
                unpriced_quotes,
                league_name="NHL",
            )
        self.assertTrue(unpriced_results)
        for result in unpriced_results:
            self.assertIsNone(result["ev"])
            self.assertEqual(result["recommended_fraction"], 0)
            self.assertNotIn("СТАВИТЬ", result["verdict"])

    def test_schedule_is_saved_even_without_bookmaker_odds(self):
        events = [
            {
                "id": "ufc-card",
                "date": "2026-12-05T15:00:00Z",
                "competitions": [
                    {
                        "id": "fight-1",
                        "date": "2026-12-05T15:00:00Z",
                        "competitors": [
                            {
                                "order": 1,
                                "athlete": {"displayName": "Fighter A"},
                                "records": [
                                    {"name": "overall", "summary": "9-1-0"}
                                ],
                            },
                            {
                                "order": 2,
                                "athlete": {"displayName": "Fighter B"},
                                "records": [
                                    {"name": "overall", "summary": "4-2-1"}
                                ],
                            },
                        ],
                    }
                ],
            }
        ]

        rows = odds_collector._build_schedule_rows(
            events,
            datetime(2026, 12, 4, tzinfo=timezone.utc),
            "mma/ufc",
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "fight-1")
        self.assertEqual(rows[0][1:3], ("ufc", "UFC"))
        self.assertEqual(rows[0][4:6], ("Fighter A", "Fighter B"))
        self.assertEqual(rows[0][6:8], ("9-1-0", "4-2-1"))
        self.assertFalse(odds_collector.is_supported_event(
            "mma/ufc", {"name": "Dana White's Contender Series"}
        ))

    def test_completed_espn_result_keeps_competition_name(self):
        result = data_collector._parse_completed_competition(
            {"date": "2026-12-01T20:00:00Z"},
            {
                "date": "2026-12-01T20:00:00Z",
                "status": {"type": {"completed": True}},
                "competitors": [
                    {
                        "homeAway": "home",
                        "team": {"displayName": "Arsenal"},
                        "score": "2",
                    },
                    {
                        "homeAway": "away",
                        "team": {"displayName": "Chelsea"},
                        "score": "1",
                    },
                ],
            },
            "soccer/eng.1",
        )

        self.assertEqual(result[0], "football")
        self.assertEqual(result[-1], "Англия. Премьер-лига")
        self.assertEqual(result[-2], "home")


class TennisCollectorTests(unittest.TestCase):
    @staticmethod
    def _tennis_competition(winner="away", home_games=(1, 5), away_games=(6, 7)):
        return {
            "status": {"type": {"completed": True}},
            "competitors": [
                {
                    "homeAway": "home",
                    "order": 1,
                    "winner": winner == "home",
                    "athlete": {"displayName": "Nikoloz Basilashvili"},
                    "linescores": [{"value": float(g)} for g in home_games],
                },
                {
                    "homeAway": "away",
                    "order": 2,
                    "winner": winner == "away",
                    "athlete": {"displayName": "Marc-Andrea Huesler"},
                    "linescores": [{"value": float(g)} for g in away_games],
                },
            ],
        }

    def test_tennis_leagues_are_registered(self):
        self.assertEqual(
            espn_client.ESPN_LEAGUES["tennis/atp"],
            {"sport": "tennis", "league_name": "ATP"},
        )
        self.assertEqual(
            espn_client.ESPN_LEAGUES["tennis/wta"],
            {"sport": "tennis", "league_name": "WTA"},
        )

    def test_tennis_matches_come_from_singles_groupings(self):
        event = {
            "competitions": None,
            "groupings": [
                {
                    "grouping": {"slug": "mens-singles"},
                    "competitions": [{"id": "s1"}, "not-a-dict"],
                },
                {
                    "grouping": {"slug": "mens-doubles"},
                    "competitions": [{"id": "d1"}],
                },
            ],
        }

        competitions = espn_client.event_competitions(event)

        self.assertEqual(
            [competition["id"] for competition in competitions], ["s1"]
        )

    def test_team_competitions_still_read_competitions_first(self):
        event = {
            "competitions": [{"id": "c1"}],
            "groupings": [{"competitions": [{"id": "g1"}]}],
        }

        self.assertEqual(
            [c["id"] for c in espn_client.event_competitions(event)], ["c1"]
        )

    def test_tennis_competitor_names_use_athletes(self):
        competition = {
            "competitors": [
                {
                    "homeAway": "home",
                    "order": 1,
                    "athlete": {"displayName": "Carlos Alcaraz"},
                },
                {
                    "homeAway": "away",
                    "order": 2,
                    "athlete": {"displayName": "Jannik Sinner"},
                },
            ],
        }

        self.assertEqual(
            espn_client.competitor_names(competition, "tennis"),
            ("Carlos Alcaraz", "Jannik Sinner"),
        )

    def test_tennis_completed_match_stores_games_and_match_winner(self):
        event = {"date": "2026-06-06T09:00:00Z"}

        result = data_collector._parse_completed_competition(
            event, self._tennis_competition(), "tennis/atp"
        )

        self.assertIsNotNone(result)
        self.assertEqual(result[0], "tennis")
        self.assertEqual(
            result[2:5],
            ("Nikoloz Basilashvili", "Marc-Andrea Huesler", 6),
        )
        self.assertEqual(result[5], 13)
        # The match winner comes from the winner flag: sets decide the
        # match even when the games totals would tie.
        self.assertEqual(result[6], "away")
        self.assertEqual(result[7], "ATP")

    def test_tennis_games_tie_is_resolved_by_the_winner_flag(self):
        event = {"date": "2026-06-06T09:00:00Z"}
        # 2-6 6-4 6-4: the winner has as many games as the loser.
        competition = self._tennis_competition(
            winner="home", home_games=(2, 6, 6), away_games=(6, 4, 4)
        )

        result = data_collector._parse_completed_competition(
            event, competition, "tennis/wta"
        )

        self.assertIsNotNone(result)
        self.assertEqual(result[5:7], (14, "home"))

    def test_tennis_retired_match_without_games_is_skipped(self):
        event = {"date": "2026-06-06T09:00:00Z"}
        competition = self._tennis_competition()
        competition["competitors"][1]["linescores"] = []

        self.assertIsNone(
            data_collector._parse_completed_competition(
                event, competition, "tennis/atp"
            )
        )

    def test_tennis_conflicting_winner_flags_are_skipped(self):
        event = {"date": "2026-06-06T09:00:00Z"}
        competition = self._tennis_competition()
        competition["competitors"][0]["winner"] = True
        competition["competitors"][1]["winner"] = True

        self.assertIsNone(
            data_collector._parse_completed_competition(
                event, competition, "tennis/atp"
            )
        )

    def test_tennis_tournament_started_before_range_is_still_collected(self):
        # A tennis event is a whole tournament: its date is the start of
        # the tournament, so matches inside the requested range must be
        # collected even when the tournament began before it.
        tournament = {
            "id": "49-2026",
            "date": "2026-10-26T04:00:00Z",
            "groupings": [
                {
                    "grouping": {"slug": "mens-singles"},
                    "competitions": [self._tennis_competition()],
                },
            ],
        }
        tournament["groupings"][0]["competitions"][0]["date"] = (
            "2026-11-01T09:00:00Z"
        )

        with patch.object(
            data_collector,
            "fetch_events",
            return_value=[tournament],
        ):
            results = data_collector._completed_results_for_range(
                "tennis/atp",
                datetime(2026, 11, 1).date(),
                datetime(2026, 11, 2).date(),
                Mock(),
            )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][1].date(), datetime(2026, 11, 1).date())


class SofaTennisScheduleTests(unittest.TestCase):
    """Supplementary Sofascore feed for the December tour pause."""

    REFRESHED_AT = datetime(2025, 12, 15, 12, 0, tzinfo=timezone.utc)

    @staticmethod
    def _sofa_event(
        event_id,
        category,
        home="Novak Djokovic",
        away="Jannik Sinner",
        tournament_name="Brisbane International",
        hours_ahead=24,
    ):
        start = SofaTennisScheduleTests.REFRESHED_AT + timedelta(
            hours=hours_ahead
        )
        return {
            "id": event_id,
            "tournament": {
                "category": {"name": category},
                "name": tournament_name,
            },
            "homeTeam": {"name": home},
            "awayTeam": {"name": away},
            "startTimestamp": int(start.timestamp()),
        }

    def test_singles_categories_map_to_menu_leagues(self):
        events = [
            self._sofa_event(1, "ATP"),
            self._sofa_event(2, "WTA", home="Aryna Sabalenka"),
            self._sofa_event(3, "ATP Challenger"),
            self._sofa_event(4, "WTA 125", home="Elena Prisadkaya"),
        ]

        rows = odds_collector._build_sofa_tennis_rows(
            events, self.REFRESHED_AT
        )

        self.assertEqual([row[0] for row in rows], [
            "sofa-1", "sofa-2", "sofa-3", "sofa-4",
        ])
        self.assertEqual(
            [row[2] for row in rows], ["ATP", "WTA", "ATP", "WTA"]
        )
        self.assertEqual(
            [row[3] for row in rows],
            [
                self.REFRESHED_AT + timedelta(hours=24),
                self.REFRESHED_AT + timedelta(hours=24),
                self.REFRESHED_AT + timedelta(hours=24),
                self.REFRESHED_AT + timedelta(hours=24),
            ],
        )

    def test_doubles_juniors_and_other_tours_are_filtered(self):
        events = [
            self._sofa_event(
                1, "ATP", tournament_name="Battle of the Balkans Doubles"
            ),
            self._sofa_event(2, "ITF Men"),
            self._sofa_event(3, "Juniors"),
            self._sofa_event(4, "UTR"),
        ]

        rows = odds_collector._build_sofa_tennis_rows(
            events, self.REFRESHED_AT
        )

        self.assertEqual(rows, [])

    def test_past_and_tbd_events_are_skipped(self):
        past = self._sofa_event(1, "ATP", hours_ahead=-2)
        tbd = self._sofa_event(
            2, "WTA", home="TBD", away="Coco Gauff"
        )
        no_timestamp = {"id": 3, "tournament": {
            "category": {"name": "ATP"}, "name": "X",
        }}

        rows = odds_collector._build_sofa_tennis_rows(
            [past, tbd, no_timestamp], self.REFRESHED_AT
        )

        self.assertEqual(rows, [])

    def test_fetch_silently_skips_blocked_or_broken_days(self):
        good_payload = {
            "events": [self._sofa_event(7, "ATP", hours_ahead=30)]
        }
        good_response = Mock(status_code=200)
        good_response.json.return_value = good_payload
        good_response.raise_for_status.return_value = None
        session = Mock()
        # Two hosts per day: day 1 fails on both, day 2 succeeds via the
        # mirror host, day 3 fails on both — the good day still lands.
        blocked = requests.RequestException("blocked")
        session.get.side_effect = [
            blocked, blocked,
            blocked, good_response,
            blocked, blocked,
        ]

        with patch.object(
            odds_collector.requests, "Session", return_value=session
        ):
            events = odds_collector.fetch_sofa_tennis_events(
                refreshed_at=self.REFRESHED_AT
            )

        self.assertEqual([event["id"] for event in events], [7])

    def test_sofa_rows_dedupe_against_espn_on_names_and_day(self):
        espn_time = self.REFRESHED_AT + timedelta(hours=24)
        espn_rows = [(
            "espn-1", "tennis", "ATP", espn_time,
            "Jannik Sinner", "Novak Djokovic", None, None, self.REFRESHED_AT,
        )]
        sofa_rows = [(
            "sofa-1", "tennis", "ATP", espn_time,
            "Novak Djokovic", "Jannik Sinner", None, None, self.REFRESHED_AT,
        ), (
            "sofa-2", "tennis", "WTA", espn_time,
            "Coco Gauff", "Aryna Sabalenka", None, None, self.REFRESHED_AT,
        )]

        merged = odds_collector.merge_sofa_tennis_rows(espn_rows, sofa_rows)

        # The Sinner–Djokovic game is already known to ESPN (even with
        # flipped home/away); only the new WTA game is added.
        self.assertEqual([row[0] for row in merged], ["sofa-2"])

    def _espn_tennis_event(self, event_id="e1"):
        start = datetime.now(timezone.utc) + timedelta(hours=24)
        return {
            "id": event_id,
            "date": f"{start:%Y-%m-%dT%H:%M:%SZ}",
            "competitions": [{
                "id": "c1",
                "date": f"{start:%Y-%m-%dT%H:%M:%SZ}",
                "competitors": [
                    {
                        "homeAway": "home",
                        "order": 1,
                        "athlete": {"displayName": "Novak Djokovic"},
                    },
                    {
                        "homeAway": "away",
                        "order": 2,
                        "athlete": {"displayName": "Jannik Sinner"},
                    },
                ],
            }],
        }

    def test_upcoming_collection_supplements_espn_and_survives_failure(self):
        espn_event = self._espn_tennis_event()
        sofa_row = (
            "sofa-9", "tennis", "WTA", self.REFRESHED_AT + timedelta(hours=20),
            "Coco Gauff", "Aryna Sabalenka", None, None, self.REFRESHED_AT,
        )
        saved_rows = []
        # Sofascore в v6.2.0 отключён по умолчанию (HTTP 403) — тест
        # явным образом включает его и восстанавливает состояние.
        odds_collector.set_sofascore_enabled(True)
        self.addCleanup(odds_collector.set_sofascore_enabled, False)

        with (
            patch.object(
                odds_collector, "_fetch_events", return_value=[espn_event]
            ),
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(
                odds_collector,
                "save_current_matches",
                side_effect=lambda rows: saved_rows.extend(rows),
            ),
            patch.object(
                odds_collector, "save_current_odds", return_value=0
            ),
            patch.object(odds_collector, "prune_stale_data"),
            patch.object(
                odds_collector,
                "fetch_sofa_tennis_events",
                return_value=[{"id": 9}],
            ) as sofa_fetch,
            patch.object(
                odds_collector,
                "_build_sofa_tennis_rows",
                return_value=[sofa_row],
            ),
        ):
            odds_collector.fetch_and_save_upcoming_odds(
                league="tennis/atp"
            )

        sofa_fetch.assert_called_once()
        self.assertIn("sofa-9", [row[0] for row in saved_rows])
        # The ESPN game must not be duplicated by the same-day sofa entry.
        self.assertEqual(
            sum(row[0] == "c1" for row in saved_rows), 1
        )
        self.assertEqual(len(saved_rows), 2)

    def test_sofa_failure_never_breaks_the_espn_run(self):
        espn_event = self._espn_tennis_event()
        saved_rows = []

        with (
            patch.object(
                odds_collector, "_fetch_events", return_value=[espn_event]
            ),
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(
                odds_collector,
                "save_current_matches",
                side_effect=lambda rows: saved_rows.extend(rows),
            ),
            patch.object(
                odds_collector, "save_current_odds", return_value=0
            ),
            patch.object(odds_collector, "prune_stale_data"),
            patch.object(
                odds_collector,
                "fetch_sofa_tennis_events",
                side_effect=RuntimeError("feed down"),
            ),
        ):
            # Must not raise: the ESPN schedule is still saved.
            odds_collector.fetch_and_save_upcoming_odds(
                league="tennis/atp"
            )

        self.assertEqual([row[0] for row in saved_rows], ["c1"])


class TennisModelTests(unittest.TestCase):
    def setUp(self):
        predictor.clear_score_matrix_cache()

    @staticmethod
    def _tennis_games_matrix():
        distribution = predictor._normal_score_distribution(11.5, 2.5)
        return predictor._score_matrix(distribution, distribution)

    @staticmethod
    def _quote(market_type, selection, line, odds):
        return {
            "market_type": market_type,
            "market_line": line,
            "selection": selection,
            "odds": odds,
            "bookmaker": "Book",
            "bookmaker_key": "book",
            "last_updated_at": None,
        }

    def test_elo_ratings_conserve_total_rating(self):
        results = [
            ("Player A", "Player B", True),
            ("Player C", "Player A", True),
            ("Player B", "Player C", False),
        ]

        ratings = predictor.tennis_elo_ratings(results)

        self.assertEqual(len(ratings), 3)
        self.assertAlmostEqual(
            sum(ratings.values()), 3 * predictor.TENNIS_BASE_ELO
        )

    def test_elo_ratings_rank_players_by_results(self):
        results = [("Champion", "Rookie", True)] * 10

        ratings = predictor.tennis_elo_ratings(results)

        self.assertGreater(ratings["champion"], ratings["rookie"])
        self.assertGreater(
            predictor.expected_score_from_elo(
                ratings["champion"] - ratings["rookie"]
            ),
            0.75,
        )

    def test_tennis_match_probability_falls_back_to_win_rates(self):
        with patch.object(
            predictor, "get_tennis_results", return_value=[]
        ), patch.object(
            predictor,
            "get_team_win_stats",
            return_value={
                "player a": {"wins": 8, "match_count": 10},
                "player b": {"wins": 4, "match_count": 10},
            },
        ):
            probability = predictor._tennis_match_probability(
                "Player A", "Player B", "ATP"
            )

        self.assertAlmostEqual(
            probability,
            ((8 + 3) / 16) / ((8 + 3) / 16 + (4 + 3) / 16),
        )

    def test_tennis_moneyline_is_priced_from_elo(self):
        # Player A beat Player B four times: Elo expects home to win.
        history = [("Player A", "Player B", True)] * 4
        quotes = [
            self._quote("moneyline", "home", 0.0, 2.0),
            self._quote("moneyline", "away", 0.0, 1.8),
        ]

        with patch.object(
            predictor, "get_tennis_results", return_value=history
        ), patch.object(
            predictor, "get_team_goal_stats", return_value=[]
        ):
            home_result, away_result = predictor.analyze_match(
                "tennis", "Player A", "Player B", quotes,
                league_name="ATP", strategy_mode="balanced",
            )

        self.assertEqual(home_result["selection"], "home")
        self.assertEqual(away_result["selection"], "away")
        self.assertGreater(home_result["raw_model_prob"], 0.5)
        self.assertAlmostEqual(
            home_result["raw_model_prob"] + away_result["raw_model_prob"],
            1.0,
        )
        # The Elo probability blends with the margin-free market line.
        self.assertLess(
            home_result["model_prob"], home_result["raw_model_prob"]
        )
        self.assertGreater(
            home_result["model_prob"], home_result["market_prob"]
        )
        self.assertAlmostEqual(
            home_result["model_prob"] + away_result["model_prob"], 1.0
        )

    def test_tennis_moneyline_without_data_uses_the_market_only(self):
        quotes = [
            self._quote("moneyline", "home", 0.0, 2.0),
            self._quote("moneyline", "away", 0.0, 1.8),
        ]
        overround = 1 / 2.0 + 1 / 1.8

        with patch.object(
            predictor, "get_tennis_results", return_value=[]
        ), patch.object(
            predictor, "get_team_goal_stats", return_value=[]
        ), patch.object(
            predictor, "get_team_win_stats", return_value={}
        ):
            home_result, away_result = predictor.analyze_match(
                "tennis", "Player A", "Player B", quotes,
                league_name="ATP", strategy_mode="balanced",
            )

        self.assertAlmostEqual(
            home_result["raw_model_prob"],
            (1 / 2.0) / overround,
        )
        self.assertAlmostEqual(
            away_result["raw_model_prob"],
            (1 / 1.8) / overround,
        )

    def test_tennis_draw_quote_is_not_priced(self):
        quotes = [self._quote("moneyline", "draw", 0.0, 5.0)]

        with patch.object(
            predictor, "get_tennis_results", return_value=[]
        ), patch.object(
            predictor, "get_team_goal_stats", return_value=[]
        ), patch.object(
            predictor, "get_team_win_stats", return_value={}
        ):
            result = predictor.analyze_match(
                "tennis", "Player A", "Player B", quotes,
                league_name="ATP", strategy_mode="balanced",
            )[0]

        self.assertEqual(result["verdict"], "⚠️ НЕДОСТАТОЧНО ДАННЫХ")
        self.assertIsNone(result["model_prob"])

    def test_tennis_totals_and_spreads_come_from_the_games_matrix(self):
        quotes = [
            self._quote("total", "over", 22.5, 1.9),
            self._quote("total", "under", 22.5, 1.9),
            self._quote("spread", "home", -2.5, 1.95),
            self._quote("spread", "away", 2.5, 1.95),
        ]

        with patch.object(
            predictor, "get_tennis_results", return_value=[]
        ), patch.object(
            predictor, "get_team_win_stats", return_value={}
        ), patch.object(
            predictor,
            "get_score_probability_matrix",
            return_value=self._tennis_games_matrix(),
        ):
            results = predictor.analyze_match(
                "tennis", "Player A", "Player B", quotes,
                league_name="ATP", strategy_mode="balanced",
            )

        by_selection = {
            (result["market_type"], result["selection"]): result
            for result in results
        }
        self.assertEqual(len(by_selection), 4)
        over = by_selection[("total", "over")]
        under = by_selection[("total", "under")]
        self.assertAlmostEqual(over["model_prob"] + under["model_prob"], 1.0)
        home_handicap = by_selection[("spread", "home")]
        self.assertGreater(home_handicap["raw_model_prob"], 0.0)
        self.assertLess(home_handicap["raw_model_prob"], 1.0)

    def test_generate_markets_builds_tennis_markets(self):
        markets = None
        with patch.object(
            predictor,
            "_tennis_match_probability",
            return_value=0.62,
        ), patch.object(
            predictor,
            "get_score_probability_matrix",
            return_value=self._tennis_games_matrix(),
        ):
            markets = predictor.generate_markets(
                "tennis", "Player A", "Player B", league_name="ATP"
            )

        moneyline = {
            market["selection"]: market
            for market in markets
            if market["market_type"] == "moneyline"
        }
        self.assertEqual(set(moneyline), {"home", "away"})
        self.assertAlmostEqual(moneyline["home"]["model_prob"], 0.62)
        self.assertAlmostEqual(moneyline["away"]["model_prob"], 0.38)
        self.assertTrue(
            all(
                market["market_type"] in {"total", "spread"}
                for market in markets
                if market["market_type"] != "moneyline"
            )
        )
        self.assertTrue(
            all(
                market["outcome"] is not None
                and 0.0 <= market["model_prob"] <= 1.0
                for market in markets
            )
        )
        total_lines = {
            market["market_line"]
            for market in markets
            if market["market_type"] == "total"
        }
        self.assertTrue(all(line % 1 for line in total_lines))

    def test_generate_markets_tennis_without_data_is_empty(self):
        with patch.object(
            predictor,
            "_tennis_match_probability",
            return_value=None,
        ), patch.object(
            predictor,
            "get_score_probability_matrix",
            return_value=None,
        ):
            markets = predictor.generate_markets(
                "tennis", "Player A", "Player B", league_name="ATP"
            )

        self.assertEqual(markets, [])


class LeagueSettingsTests(unittest.TestCase):
    def test_resolve_leagues_explicit_none_and_filtered(self):
        self.assertEqual(
            espn_client.resolve_leagues("hockey/nhl"), ["hockey/nhl"]
        )
        self.assertEqual(
            espn_client.resolve_leagues(), list(espn_client.ESPN_LEAGUES)
        )
        self.assertEqual(
            espn_client.resolve_leagues(None, ["tennis/wta", "tennis/atp"]),
            ["tennis/atp", "tennis/wta"],
        )

    def test_resolve_leagues_rejects_unknown_code(self):
        with self.assertRaises(ValueError):
            espn_client.resolve_leagues("soccer/unknown")

    def test_validate_user_settings_normalizes_enabled_leagues(self):
        validated = predictor.validate_user_settings({
            **predictor.DEFAULT_USER_SETTINGS,
            "enabled_leagues": [" tennis/atp ", "tennis/atp", "hockey/nhl"],
        })
        self.assertEqual(
            validated["enabled_leagues"], ["tennis/atp", "hockey/nhl"]
        )

    def test_validate_user_settings_rejects_bad_enabled_leagues(self):
        for value in (42, ["tennis/atp", ""], "tennis/atp"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    predictor.validate_user_settings({
                        **predictor.DEFAULT_USER_SETTINGS,
                        "enabled_leagues": value,
                    })

    def test_disabled_leagues_are_not_collected_from_history(self):
        with (
            patch.object(
                data_collector, "get_last_collected_dates", return_value={}
            ),
            patch.object(
                data_collector, "_completed_results_for_range",
                return_value=[],
            ) as parse,
            patch.object(
                data_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(data_collector, "set_collected_through"),
            patch.object(data_collector, "add_match_results", return_value=0),
        ):
            data_collector.fetch_and_save_football_history(
                enabled_leagues=["tennis/atp"]
            )

        requested = {call.args[0] for call in parse.call_args_list}
        self.assertEqual(requested, {"tennis/atp"})

    def test_disabled_leagues_are_not_collected_from_odds(self):
        with (
            patch.object(
                odds_collector, "_fetch_events", return_value=[]
            ) as fetch,
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(odds_collector, "save_current_matches"),
            patch.object(odds_collector, "save_current_odds", return_value=0),
            patch.object(odds_collector, "prune_stale_data"),
        ):
            odds_collector.fetch_and_save_upcoming_odds(
                days_ahead=1, enabled_leagues=["tennis/atp"]
            )

        requested = {call.args[0] for call in fetch.call_args_list}
        self.assertEqual(requested, {"tennis/atp"})


class ExpandedFootballLeaguesTests(unittest.TestCase):
    NEW_LEAGUES = {
        "soccer/ger.1": "Германия. Бундеслига",
        "soccer/fra.1": "Франция. Лига 1",
        "soccer/ned.1": "Нидерланды. Эредивизи",
        "soccer/por.1": "Португалия. Примейра",
        "soccer/usa.1": "США. MLS",
    }

    @staticmethod
    def _completed_competition(home, away, home_score, away_score):
        return {
            "status": {"type": {"completed": True}},
            "date": "2026-03-15T17:30:00Z",
            "competitors": [
                {
                    "homeAway": "home",
                    "team": {"displayName": home},
                    "score": str(home_score),
                },
                {
                    "homeAway": "away",
                    "team": {"displayName": away},
                    "score": str(away_score),
                },
            ],
        }

    def test_new_leagues_are_registered_with_football_sport(self):
        for code, name in self.NEW_LEAGUES.items():
            with self.subTest(league=code):
                entry = espn_client.ESPN_LEAGUES[code]
                self.assertEqual(entry["sport"], "football")
                self.assertEqual(entry["league_name"], name)

    def test_new_leagues_are_resolved_by_the_allowlist(self):
        enabled = list(self.NEW_LEAGUES)
        self.assertEqual(
            espn_client.resolve_leagues(None, enabled), enabled
        )

    def test_new_leagues_appear_in_sidebar_navigation(self):
        football_leagues = {
            label
            for sport, _, leagues in gui.NAVIGATION_SECTIONS
            if sport == "football"
            for label, _ in leagues
        }
        for name in self.NEW_LEAGUES.values():
            self.assertIn(name, football_leagues)

    def test_new_league_results_are_parsed_with_correct_names(self):
        event = {"date": "2026-03-15T17:30:00Z"}
        for code, name in self.NEW_LEAGUES.items():
            with self.subTest(league=code):
                competition = self._completed_competition(
                    "Bayern Munich", "Borussia Dortmund", 2, 1
                )
                result = data_collector._parse_completed_competition(
                    event, competition, code
                )
                self.assertIsNotNone(result)
                self.assertEqual(result[0], "football")
                self.assertEqual(result[7], name)
                self.assertEqual(result[2:7], (
                    "Bayern Munich", "Borussia Dortmund", 2, 1, "home",
                ))

    def test_mls_season_start_uses_february_override(self):
        self.assertEqual(
            data_collector._season_start_for_league(
                "soccer/usa.1", datetime(2026, 1, 20, tzinfo=timezone.utc)
            ),
            date(2025, 2, 1),
        )
        self.assertEqual(
            data_collector._season_start_for_league(
                "soccer/usa.1", datetime(2026, 3, 1, tzinfo=timezone.utc)
            ),
            date(2026, 2, 1),
        )
        # European leagues keep the sport-wide July start.
        self.assertEqual(
            data_collector._season_start_for_league(
                "soccer/ger.1", datetime(2026, 3, 1, tzinfo=timezone.utc)
            ),
            date(2025, 7, 1),
        )

    def test_new_league_teams_are_translated_for_display(self):
        samples = {
            "soccer/ger.1": ("Bayern Munich", "Бавария"),
            "soccer/fra.1": ("Paris Saint-Germain", "Пари Сен-Жермен"),
            "soccer/ned.1": ("PSV Eindhoven", "ПСВ"),
            "soccer/por.1": ("Benfica", "Бенфика"),
            "soccer/usa.1": ("Inter Miami CF", "Интер Майами"),
        }
        for code, (raw, expected) in samples.items():
            with self.subTest(league=code):
                self.assertEqual(predictor.display_team_name(raw), expected)


class PredictionJournalTests(unittest.TestCase):
    def _signal(self, **overrides):
        signal = {
            "sport": "football",
            "league_name": "Германия. Бундеслига",
            "external_event_id": "event-j1",
            "match_date": (
                datetime.now(timezone.utc) + timedelta(days=2)
            ),
            "home_team": "Bayern Munich",
            "away_team": "Borussia Dortmund",
            "market_type": "moneyline",
            "market_line": 0,
            "selection": "home",
            "outcome": "home",
            "bookmaker": "Book A",
            "odds": 2.0,
            "model_prob": 0.55,
            "ev": 0.1,
            "verdict": "✅ СТАВИТЬ",
        }
        signal.update(overrides)
        return signal

    def _save_signal(self, **overrides):
        self.assertEqual(
            database.save_prediction_signals([self._signal(**overrides)]), 1
        )

    def test_journal_returns_pre_match_signals_with_all_fields(self):
        with _temp_database():
            self._save_signal()
            rows = database.get_predictions_journal()
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["sport"], "football")
            self.assertEqual(row["home_team"], "Bayern Munich")
            self.assertEqual(row["market_type"], "moneyline")
            self.assertEqual(row["selection"], "home")
            self.assertEqual(row["odds"], 2.0)
            self.assertEqual(row["model_prob"], 0.55)
            self.assertIsNone(row["closing_odds"])
            self.assertEqual(row["status"], "pending")
            self.assertIsNone(row["settled_at"])
            # The signal was written before the match: created_at must
            # predate the kickoff stored in match_date.
            self.assertLess(row["created_at"], row["match_date"])

    def test_journal_filters_by_sport_status_and_period(self):
        with _temp_database():
            self._save_signal()
            self._save_signal(
                external_event_id="event-j2",
                sport="hockey",
                league_name="NHL",
                home_team="Boston Bruins",
                away_team="Toronto Maple Leafs",
            )
            self._save_signal(
                external_event_id="event-j3",
                match_date=(
                    datetime.now(timezone.utc) - timedelta(days=60)
                ),
            )
            football_rows = database.get_predictions_journal(
                sport="football"
            )
            self.assertEqual(
                {row["external_event_id"] for row in football_rows},
                {"event-j1", "event-j3"},
            )
            pending_rows = database.get_predictions_journal(
                status="pending"
            )
            self.assertEqual(len(pending_rows), 3)
            # The 30-day window around now excludes the 60-day-old match.
            window_rows = database.get_predictions_journal(
                date_from=datetime.now(timezone.utc) - timedelta(days=30),
                date_to=datetime.now(timezone.utc) + timedelta(days=30),
            )
            self.assertEqual(
                {row["external_event_id"] for row in window_rows},
                {"event-j1", "event-j2"},
            )
            # Newest match first.
            ordered = database.get_predictions_journal()
            dates = [row["match_date"] for row in ordered]
            self.assertEqual(dates, sorted(dates, reverse=True))

    def test_closing_odds_update_touches_only_pending_pre_match_rows(self):
        with _temp_database():
            self._save_signal()
            row = database.get_predictions_journal()[0]
            # Mark the prediction settled: a later line refresh must not
            # overwrite its closing odds anymore.
            connection = sqlite3.connect(os.environ["BETTING_ADVISOR_DB"])
            connection.execute(
                "UPDATE predictions_history SET status = 'won', "
                "actual_home_score = 2, actual_away_score = 1, "
                "settled_at = ? WHERE id = ?",
                (datetime.now(timezone.utc), row["id"]),
            )
            connection.commit()
            connection.close()

            updated = database.update_closing_odds([
                {
                    "sport": "football",
                    "league_name": "Германия. Бундеслига",
                    "external_event_id": "event-j1",
                    "match_date": (
                        datetime.now(timezone.utc) + timedelta(days=2)
                    ),
                    "home_team": "Bayern Munich",
                    "away_team": "Borussia Dortmund",
                    "market_type": "moneyline",
                    "market_line": 0,
                    "selection": "home",
                    "odds": 2.2,
                },
            ])
            self.assertEqual(updated, 0)
            self.assertIsNone(
                database.get_predictions_journal()[0]["closing_odds"]
            )

    def test_journal_market_labels_cover_stored_markets(self):
        self.assertEqual(
            gui._journal_market_label("moneyline", "home", 0), "П1"
        )
        self.assertEqual(
            gui._journal_market_label("moneyline", "draw", 0), "Х"
        )
        self.assertEqual(
            gui._journal_market_label("total", "over", 2.5), "ТБ 2.5"
        )
        self.assertEqual(
            gui._journal_market_label("total", "under", 2.5), "ТМ 2.5"
        )
        self.assertEqual(
            gui._journal_market_label("spread", "home", -0.5), "Ф1 -0.5"
        )
        self.assertEqual(
            gui._journal_market_label("both_teams_to_score", "yes", 0),
            "ОЗ да",
        )

    def test_flat_stake_ev_math_and_guards(self):
        self.assertAlmostEqual(gui._flat_stake_ev(2.0, 0.6), 20.0)
        self.assertAlmostEqual(gui._flat_stake_ev(1.5, 0.5), -25.0)
        self.assertIsNone(gui._flat_stake_ev(None, 0.6))
        self.assertIsNone(gui._flat_stake_ev(2.0, None))
        self.assertIsNone(gui._flat_stake_ev(1.0, 0.6))
        self.assertIsNone(gui._flat_stake_ev(2.0, 1.5))

    def _journal_app_stub(self, period):
        app = SimpleNamespace()
        app.journal_sport_selector = Mock()
        app.journal_sport_selector.get.return_value = "Все виды спорта"
        app.journal_period_selector = Mock()
        app.journal_period_selector.get.return_value = period
        app.journal_status_var = SimpleNamespace(
            get=lambda: gui.JOURNAL_STATUS_LABELS[""]
        )
        app.journal_tree = Mock()
        app.journal_tree.get_children.return_value = ()
        app.journal_status = Mock()
        app._journal_rows = []
        app.theme_colors = {"muted": "gray", "negative": "red"}
        # Bind the real filters helper: it reads the stub selectors above.
        app._journal_filters = (
            lambda: gui.BettingAdvisorApp._journal_filters(app)
        )
        app._journal_table_rows = (
            lambda rows: gui.BettingAdvisorApp._journal_table_rows(app, rows)
        )
        app._journal_result_label = (
            lambda row: gui.BettingAdvisorApp._journal_result_label(app, row)
        )
        return app

    def test_journal_page_renders_rows_from_the_database(self):
        with _temp_database():
            self._save_signal()
            app = self._journal_app_stub("Всё время")

            gui.BettingAdvisorApp._refresh_journal_page(app)

            self.assertEqual(len(app._journal_rows), 1)
            self.assertEqual(app.journal_tree.insert.call_count, 1)
            values = app.journal_tree.insert.call_args.kwargs["values"]
            self.assertIn("Бавария — Боруссия Дортмунд", values[0])
            self.assertEqual(values[4], "2.00")
            self.assertEqual(values[5], "55.0")
            self.assertEqual(values[9], "Ожидание")
            status_text = (
                app.journal_status.configure.call_args.kwargs["text"]
            )
            self.assertIn("Записей: 1", status_text)

    def test_journal_page_reports_missing_data_honestly(self):
        with _temp_database():
            app = self._journal_app_stub("7 дней")

            gui.BettingAdvisorApp._refresh_journal_page(app)

            self.assertEqual(app._journal_rows, [])
            app.journal_tree.insert.assert_not_called()
            status_text = (
                app.journal_status.configure.call_args.kwargs["text"]
            )
            self.assertIn("Недостаточно данных", status_text)


class EfficiencyDashboardTests(unittest.TestCase):
    """Страница «Эффективность»: метрики flat-stake 1 ед. по периодам."""

    def _row(self, **overrides):
        row = {
            "status": "won",
            "odds": 2.0,
            "model_prob": 0.55,
            "closing_odds": None,
            "settled_at": datetime.now(timezone.utc) - timedelta(days=1),
            "created_at": datetime.now(timezone.utc) - timedelta(days=3),
        }
        row.update(overrides)
        return row

    def test_efficiency_metrics_flat_stake_math(self):
        metrics = gui.compute_efficiency_metrics([
            self._row(odds=2.5, model_prob=0.5, closing_odds=2.0),
            self._row(status="lost", odds=1.8, model_prob=0.6),
            # Pending rows carry no outcome: excluded everywhere.
            self._row(status="pending", odds=3.0, model_prob=0.4),
        ])
        self.assertEqual(metrics["bets"], 2)
        self.assertEqual(metrics["wins"], 1)
        self.assertAlmostEqual(metrics["win_rate"], 50.0)
        # profit = (2.5 - 1) - 1 = 0.5 units over 2 bets.
        self.assertAlmostEqual(metrics["profit"], 0.5)
        self.assertAlmostEqual(metrics["roi"], 25.0)
        # Equity curve 1.5 -> 0.5: drawdown from the peak is 1.0.
        self.assertAlmostEqual(metrics["max_drawdown"], 1.0)
        # Brier over the two settled rows: ((0.5-1)^2 + (0.6-0)^2) / 2.
        self.assertAlmostEqual(metrics["brier"], (0.25 + 0.36) / 2)
        # CLV = (2.0 / 2.5 - 1) * 100 for the row with a closing line.
        self.assertAlmostEqual(metrics["avg_clv"], -20.0)
        self.assertEqual(metrics["clv_samples"], 1)

    def test_efficiency_period_filter_uses_settle_time(self):
        now = datetime.now(timezone.utc)
        metrics = gui.compute_efficiency_metrics(
            [
                self._row(odds=2.0, settled_at=now - timedelta(days=10)),
                self._row(odds=3.0, settled_at=now - timedelta(days=2)),
            ],
            since=now - timedelta(days=7),
        )
        self.assertEqual(metrics["bets"], 1)
        self.assertAlmostEqual(metrics["profit"], 2.0)

    def test_efficiency_without_settled_rows_reports_no_data(self):
        metrics = gui.compute_efficiency_metrics(
            [self._row(status="pending")]
        )
        self.assertEqual(metrics["bets"], 0)
        self.assertIsNone(metrics["roi"])
        self.assertIsNone(metrics["win_rate"])
        self.assertIsNone(metrics["brier"])
        self.assertEqual(metrics["equity"], [])

    def test_efficiency_rows_exclude_chess_and_pending(self):
        with _temp_database():
            signal = {
                "sport": "football",
                "league_name": "Германия. Бундеслига",
                "external_event_id": "event-j1",
                "match_date": datetime.now(timezone.utc) + timedelta(days=2),
                "home_team": "Bayern Munich",
                "away_team": "Borussia Dortmund",
                "market_type": "moneyline",
                "market_line": 0,
                "selection": "home",
                "outcome": "home",
                "bookmaker": "Book A",
                "odds": 2.0,
                "model_prob": 0.55,
                "ev": 0.1,
                "verdict": "✅ СТАВИТЬ",
            }
            chess_signal = dict(signal, sport="chess", external_event_id="e2")
            pending_signal = dict(
                signal, external_event_id="event-j3", market_line=2.5,
                market_type="total", selection="over",
            )
            self.assertEqual(
                database.save_prediction_signals(
                    [signal, chess_signal, pending_signal]
                ),
                3,
            )
            connection = sqlite3.connect(os.environ["BETTING_ADVISOR_DB"])
            connection.execute(
                "UPDATE predictions_history SET status = 'won', "
                "settled_at = ? WHERE external_event_id = 'event-j1'",
                (datetime.now(timezone.utc),),
            )
            connection.commit()
            connection.close()

            rows = database.get_efficiency_rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "won")
            self.assertEqual(rows[0]["odds"], 2.0)
            # Pending football row is still counted in the honesty line;
            # the pending chess row is excluded everywhere.
            self.assertEqual(database.count_pending_predictions(), 1)
            self.assertEqual(
                database.count_pending_predictions(sport="football"), 1
            )
            self.assertEqual(
                database.count_pending_predictions(sport="chess"), 0
            )

    def test_performance_page_period_cards_exist(self):
        self.assertEqual(
            [label for label, _days in gui.EFFICIENCY_PERIODS],
            ["7 дней", "30 дней", "90 дней", "Всё время"],
        )
        self.assertEqual(
            set(gui.PERFORMANCE_METRIC_LABELS),
            {"bets", "win_rate", "roi", "profit", "max_drawdown",
             "brier", "avg_clv"},
        )


class BestOddsSourceTests(unittest.TestCase):
    """Этап 5: лучший кэф среди источников current_odds (bookmaker_key)."""

    def _quote(self, selection, odds, bookmaker_key="espn", line=0):
        return {
            "market_type": "moneyline",
            "market_line": line,
            "selection": selection,
            "odds": odds,
            "bookmaker": bookmaker_key,
            "bookmaker_key": bookmaker_key,
            "last_updated_at": None,
        }

    def _analyze_home(self, quotes):
        score_matrix = [[0.0] * 3 for _ in range(3)]
        score_matrix[0][0] = 1.0
        with patch.object(
            predictor, "get_score_probability_matrix",
            return_value=score_matrix,
        ):
            return predictor.analyze_match(
                "football", "Chelsea", "Liverpool", quotes
            )

    def test_best_odds_picked_across_sources(self):
        results = self._analyze_home([
            self._quote("home", 2.0, "espn"),
            self._quote("draw", 3.4, "espn"),
            self._quote("away", 3.6, "espn"),
            self._quote("home", 2.15, "sofascore"),
            self._quote("draw", 3.3, "sofascore"),
            self._quote("away", 3.5, "sofascore"),
        ])
        by_selection = {r["selection"]: r for r in results}
        self.assertEqual(by_selection["home"]["best_odds"], 2.15)
        self.assertEqual(
            by_selection["home"]["best_odds_source"], "sofascore"
        )
        self.assertEqual(by_selection["draw"]["best_odds"], 3.4)
        self.assertEqual(by_selection["draw"]["best_odds_source"], "espn")
        self.assertEqual(
            by_selection["home"]["odds_source_count"], 2
        )

    def test_single_source_best_odds_match_main_quote(self):
        results = self._analyze_home([
            self._quote("home", 2.0),
            self._quote("draw", 3.4),
            self._quote("away", 3.6),
        ])
        for result in results:
            self.assertEqual(result["best_odds"], result["odds"])
            self.assertEqual(result["odds_source_count"], 1)
            self.assertEqual(result["best_odds_source"], "espn")

    def test_invalid_quotes_never_win_best_odds(self):
        results = self._analyze_home([
            self._quote("home", 2.0, "espn"),
            self._quote("draw", 3.4, "espn"),
            self._quote("away", 3.6, "espn"),
            self._quote("home", None, "broken"),
        ])
        home = next(r for r in results if r["selection"] == "home")
        self.assertEqual(home["best_odds"], 2.0)
        self.assertEqual(home["best_odds_source"], "espn")

    def test_csv_export_neutralizes_formula_injection(self):
        self.assertEqual(gui._csv_safe("=SUM(A1)"), "'=SUM(A1)")
        self.assertEqual(gui._csv_safe("@cmd"), "'@cmd")
        # Numbers and EV strings stay untouched.
        self.assertEqual(gui._csv_safe("+12.3"), "+12.3")
        self.assertEqual(gui._csv_safe("-1.5"), "-1.5")
        self.assertEqual(gui._csv_safe("Бавария"), "Бавария")
        self.assertEqual(gui._csv_safe(2.0), 2.0)
        self.assertIsNone(gui._csv_safe(None))

    def test_best_odds_hint_only_when_beaten(self):
        beaten = {
            "best_odds": 2.15, "best_odds_source": "sofascore",
        }
        self.assertIn(
            "лучший кэф: 2.15 (sofascore)",
            event_card._best_odds_suffix(beaten, 2.0),
        )
        # Single source: the best quote equals the shown one — no hint.
        self.assertIsNone(
            event_card._best_odds_suffix({"best_odds": 2.0}, 2.0)
        )
        self.assertIsNone(
            event_card._best_odds_suffix({"best_odds": None}, 2.0)
        )
        self.assertIsNone(event_card._best_odds_suffix({}, None))


class MainAdviceSelectionTests(unittest.TestCase):
    """Главный совет: максимум EV среди сигналов «СТАВИТЬ»."""

    def _market(self, verdict, ev, prob=0.5, odds=2.0):
        return {
            "verdict": verdict, "ev": ev, "model_prob": prob,
            "odds": odds, "market_type": "moneyline", "market_line": 0,
            "selection": "home", "outcome": "П1",
        }

    def _view(self):
        import event_card
        view = SimpleNamespace(
            app=SimpleNamespace(settings={"strategy_mode": "balanced"}),
        )
        view._choose_main_advice = (
            lambda markets: event_card.EventCardView._choose_main_advice(
                view, markets
            )
        )
        return view

    def test_main_advice_is_max_ev_bet_signal(self):
        markets = [
            self._market("✅ СТАВИТЬ", 0.03, prob=0.9),
            self._market("✅ СТАВИТЬ", 0.12, prob=0.5),
            self._market("❌ ПРОПУСТИТЬ", 0.40, prob=0.3),
        ]
        chosen = self._view()._choose_main_advice(markets)
        self.assertEqual(chosen["ev"], 0.12)

    def test_main_advice_without_bet_signals_shows_best_priced(self):
        markets = [
            self._market("❌ ПРОПУСТИТЬ", 0.01),
            self._market("❌ ПРОПУСТИТЬ", -0.05),
        ]
        chosen = self._view()._choose_main_advice(markets)
        self.assertEqual(chosen["ev"], 0.01)


class AccuracyReportTests(unittest.TestCase):
    def test_accuracy_aggregation_math(self):
        rows = [
            {
                "sport": "football", "wins": 6, "losses": 4, "pushes": 2,
                "net_profit": 3.0, "avg_ev": 0.05,
            },
            {
                "sport": "tennis", "wins": 1, "losses": 1, "pushes": 0,
                "net_profit": -0.2, "avg_ev": 0.02,
            },
        ]

        report = database._aggregate_accuracy_rows(rows)

        football = report["rows"][0]
        self.assertEqual(football["settled"], 12)
        self.assertAlmostEqual(football["accuracy"], 60.0)
        self.assertAlmostEqual(football["roi"], 3.0 / 12 * 100)
        self.assertAlmostEqual(football["avg_ev"], 5.0)
        totals = report["totals"]
        self.assertEqual(totals["settled"], 14)
        self.assertAlmostEqual(totals["accuracy"], 7 / 12 * 100)
        self.assertAlmostEqual(totals["roi"], (3.0 - 0.2) / 14 * 100)

    def test_accuracy_aggregation_empty_report(self):
        report = database._aggregate_accuracy_rows([])

        self.assertEqual(report["rows"], [])
        self.assertIsNone(report["totals"]["accuracy"])
        self.assertIsNone(report["totals"]["roi"])
        self.assertEqual(report["totals"]["settled"], 0)


class TableExportTests(unittest.TestCase):
    @staticmethod
    def _row(**overrides):
        values = {
            "match_label": "Футбол · АПЛ · матч",
            "league_name": "Англия. Премьер-лига",
            "match_date": datetime(2026, 12, 5, 12, 0),
            "bookmaker": "Book",
            "updated_label": "05.12 15:00",
            "outcome": "Победа: A (П1)",
            "odds_label": "2.10",
            "probability_label": "52.0%",
            "market_probability_label": "48.0%",
            "ev_label": "+9.2%",
            "verdict": "✅ СТАВИТЬ",
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_table_export_rows_use_the_current_filter(self):
        app = object.__new__(gui.BettingAdvisorApp)
        app._get_filtered_rows = lambda: [self._row()]

        exported = app._table_export_rows()

        self.assertEqual(len(exported), 1)
        self.assertEqual(exported[0][0], "Футбол · АПЛ · матч")
        self.assertEqual(exported[0][1], "Англия. Премьер-лига")

    def test_copy_table_to_clipboard_uses_tsv_with_headers(self):
        app = object.__new__(gui.BettingAdvisorApp)
        app._get_filtered_rows = lambda: [self._row()]
        app.clipboard_clear = Mock()
        app.clipboard_append = Mock()
        app.status_label = Mock()

        app._copy_table_to_clipboard()

        payload = app.clipboard_append.call_args.args[0]
        lines = payload.split("\n")
        self.assertEqual(lines[0].split("\t"), list(gui.CSV_EXPORT_HEADERS))
        self.assertEqual(len(lines), 2)
        app.status_label.configure.assert_called_once()

    def test_export_csv_writes_excel_friendly_file(self):
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "out.csv"
            app = object.__new__(gui.BettingAdvisorApp)
            app._get_filtered_rows = lambda: [self._row(), self._row()]
            app.status_label = Mock()

            with patch.object(
                gui.filedialog,
                "asksaveasfilename",
                return_value=str(target),
            ):
                app._export_table_csv()

            text = target.read_text(encoding="utf-8-sig")
            lines = text.strip().split("\n")
            self.assertEqual(len(lines), 3)
            self.assertTrue(lines[0].startswith("Матч;"))
            self.assertEqual(text.count(";"), 3 * (len(gui.CSV_EXPORT_HEADERS) - 1))

    def test_export_of_empty_table_is_a_no_op(self):
        app = object.__new__(gui.BettingAdvisorApp)
        app._get_filtered_rows = lambda: []
        app.status_label = Mock()

        with patch.object(
            gui.filedialog, "asksaveasfilename"
        ) as dialog:
            app._export_table_csv()
        dialog.assert_not_called()


class DisplayLocalizationTests(unittest.TestCase):
    def test_team_names_are_translated_only_for_display(self):
        self.assertEqual(predictor.display_team_name("Brentford"), "Брентфорд")
        self.assertEqual(
            predictor.display_team_name("Manchester City FC"),
            "Манчестер Сити",
        )
        self.assertEqual(predictor.display_team_name("Man City"), "Манчестер Сити")
        self.assertEqual(
            predictor.display_team_name("AFC Bournemouth"),
            "Борнмут",
        )
        self.assertEqual(predictor.display_team_name("Chelsea"), "Челси")
        self.assertEqual(
            predictor.display_team_name("Real Madrid"), "Реал Мадрид"
        )
        self.assertEqual(
            predictor.display_team_name("Boston Bruins"), "Бостон Брюинз"
        )
        self.assertEqual(
            predictor.display_team_name("Boston Celtics"), "Бостон Селтикс"
        )
        self.assertEqual(predictor.display_team_name("Liverpool"), "Ливерпуль")
        self.assertEqual(
            predictor._outcome_label("moneyline", "home", 0, "Chelsea", "Liverpool"),
            "Победа: Челси (П1)",
        )
        self.assertEqual(
            predictor._outcome_label(
                "spread", "away", 1.5, "Leeds United", "Hull City"
            ),
            "Фора Халл Сити (+1.5)",
        )
        self.assertEqual(
            predictor._outcome_label(
                "team_total", "home_over", 1.5, "Leeds United", "Hull City"
            ),
            "Голы Лидс Юнайтед: больше 1.5 (ИТБ1 1.5)",
        )
        self.assertEqual(
            predictor._outcome_label(
                "total", "under", 2.5, "Leeds United", "Hull City"
            ),
            "Общий тотал: меньше 2.5 (ТМ 2.5)",
        )
        self.assertEqual(predictor.normalize_team_name("Chelsea FC"), "chelsea")

    def test_utc_timestamps_are_rendered_in_system_local_time(self):
        utc_value = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        expected = utc_value.astimezone().strftime("%d.%m %H:%M")

        self.assertEqual(gui.format_local_datetime(utc_value), expected)
        self.assertEqual(
            gui.format_local_datetime(utc_value.replace(tzinfo=None)),
            expected,
        )


class PredictionHistoryTests(unittest.TestCase):
    def _signal(self, **overrides):
        signal = {
            "sport": "football",
            "league_name": "Англия. Премьер-лига",
            "external_event_id": "event-1",
            "match_date": datetime(2026, 12, 3, 15, tzinfo=timezone.utc),
            "home_team": "Chelsea",
            "away_team": "Spurs",
            "market_type": "moneyline",
            "market_line": 0,
            "selection": "away",
            "outcome": "away",
            "bookmaker": "Book A",
            "odds": 4.0,
            "model_prob": 0.3,
            "ev": 0.2,
            "verdict": "✅ СТАВИТЬ",
        }
        signal.update(overrides)
        return signal

    def _prediction_rows(self):
        connection = sqlite3.connect(os.environ["BETTING_ADVISOR_DB"])
        connection.row_factory = sqlite3.Row
        try:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM predictions_history ORDER BY id"
                )
            ]
        finally:
            connection.close()

    def test_save_signals_deduplicates_and_keeps_the_best_ev_quote(self):
        with _temp_database():
            first = self._signal()
            better_quote = dict(
                first, bookmaker="Book B", odds=4.5, ev=0.25
            )
            skipped = dict(
                first,
                market_type="total",
                market_line=2.5,
                selection="over",
                verdict="❌ ПРОПУСТИТЬ",
            )

            self.assertEqual(
                database.save_prediction_signals(
                    [first, better_quote, skipped]
                ),
                1,
            )
            rows = self._prediction_rows()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["bookmaker"], "Book B")
            self.assertEqual(rows[0]["odds"], 4.5)
            # A second save of the same signal must not duplicate it.
            self.assertEqual(
                database.save_prediction_signals([better_quote]), 0
            )
            self.assertEqual(len(self._prediction_rows()), 1)

    def test_settlement_scores_markets_and_keeps_unmatched_pending(self):
        with _temp_database():
            day = date(2026, 12, 1)
            database.add_match_results([
                ("football", day, "Chelsea", "Spurs", 2, 1, "home", "АПЛ"),
                ("football", day, "Arsenal", "Everton", 0, 0, "draw", "АПЛ"),
                # Alias spellings must resolve to the same fixture.
                ("football", day, "Wolverhampton", "Brighton", 1, 0, "home", "АПЛ"),
            ])
            base = {
                "sport": "football",
                "league_name": "АПЛ",
                "match_date": datetime(
                    2026, 12, 1, 15, tzinfo=timezone.utc
                ),
                "bookmaker": "Book",
                "model_prob": 0.5,
                "ev": 0.1,
            }
            signals = [
                self._signal(
                    **base,
                    external_event_id="e1",
                    home_team="Chelsea",
                    selection="home",
                    outcome="П1",
                    odds=2.0,
                ),
                self._signal(
                    **base,
                    external_event_id="e2",
                    home_team="Chelsea",
                    market_type="total",
                    market_line=3.5,
                    selection="over",
                    outcome="Больше 3.5",
                    odds=1.9,
                ),
                self._signal(
                    **base,
                    external_event_id="e3",
                    home_team="Chelsea",
                    market_type="total",
                    market_line=3.0,
                    selection="over",
                    outcome="Больше 3",
                    odds=1.8,
                ),
                self._signal(
                    **base,
                    external_event_id="e4",
                    home_team="Arsenal",
                    away_team="Everton",
                    market_type="moneyline",
                    selection="away",
                    outcome="П2",
                    odds=2.0,
                ),
                self._signal(
                    **base,
                    external_event_id="e5",
                    home_team="Zeta",
                    away_team="Yankee",
                    selection="home",
                    outcome="П1",
                    odds=2.0,
                ),
                self._signal(
                    **base,
                    external_event_id="e6",
                    home_team="Wolves",
                    away_team="Brighton",
                    market_type="spread",
                    market_line=0,
                    selection="home",
                    outcome="Фора 1",
                    odds=2.0,
                ),
            ]

            self.assertEqual(database.save_prediction_signals(signals), 6)
            self.assertEqual(database.settle_predictions("football"), 5)

            statuses = {
                row["external_event_id"]: row["status"]
                for row in self._prediction_rows()
            }
            # 2:1 - moneyline home won.
            self.assertEqual(statuses["e1"], "won")
            # Total 2 goals against line 3.5 - lost.
            self.assertEqual(statuses["e2"], "lost")
            # Total exactly on the line - push.
            self.assertEqual(statuses["e3"], "push")
            # 0:0 - moneyline away lost.
            self.assertEqual(statuses["e4"], "lost")
            # No stored result: the cancelled fixture stays pending.
            self.assertEqual(statuses["e5"], "pending")
            # "Wolves" resolved against "Wolverhampton" via the alias map.
            self.assertEqual(statuses["e6"], "won")

            summary = database.get_prediction_summary("football")
            self.assertEqual(summary["wins"], 2)
            self.assertEqual(summary["losses"], 2)
            self.assertEqual(summary["pushes"], 1)
            # 2 wins at 2.0 and 2 losses cancel out; the push stakes nothing.
            self.assertAlmostEqual(summary["roi"], 0.0)


class SqliteScheduleAndOddsTests(unittest.TestCase):
    def test_schedule_query_filters_sport_and_league_optionally(self):
        with _temp_database():
            scheduled_at = datetime.now(timezone.utc) + timedelta(days=2)
            updated_at = datetime(2026, 12, 4, tzinfo=timezone.utc)
            database.save_current_matches([
                (
                    "event-1", "ufc", "UFC", scheduled_at,
                    "Fighter A", "Fighter B", None, None, None,
                    updated_at,
                ),
                (
                    "event-2", "basketball", "NBA", scheduled_at,
                    "Lakers", "Celtics", None, None, None,
                    updated_at,
                ),
            ])

            self.assertEqual(len(database.get_upcoming_matches()), 2)
            self.assertEqual(
                [row["external_event_id"]
                 for row in database.get_upcoming_matches(sport="basketball")],
                ["event-2"],
            )
            self.assertEqual(
                [row["external_event_id"]
                 for row in database.get_upcoming_matches(league_name="UFC")],
                ["event-1"],
            )
            self.assertEqual(database.get_upcoming_matches(sport="tennis"), [])

    def test_schedule_upserts_pad_missing_event_url_and_update_fixtures(self):
        with _temp_database():
            scheduled_at = datetime.now(timezone.utc) + timedelta(days=2)
            updated_at = datetime(2026, 12, 4, tzinfo=timezone.utc)
            database.save_current_matches([
                (
                    "event-1", "ufc", "UFC", scheduled_at,
                    "Fighter A", "Fighter B", None, None, updated_at,
                ),
            ])
            rows = database.get_upcoming_matches(sport="ufc")
            self.assertEqual(len(rows), 1)
            # Rows without an event_url tail are padded with NULL.
            self.assertIsNone(rows[0]["event_url"])

            url = "https://www.espn.com/soccer/match/_/gameId/701234"
            database.save_current_matches([
                (
                    "event-1", "ufc", "UFC", scheduled_at,
                    "Fighter A", "Fighter C", "10-1-0", "5-2-0", url,
                    updated_at,
                ),
            ])
            rows = database.get_upcoming_matches(sport="ufc")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["away_team"], "Fighter C")
            self.assertEqual(rows[0]["event_url"], url)
            self.assertEqual(rows[0]["away_record"], "5-2-0")

    def test_legacy_odds_without_event_id_upsert_by_fixture_key(self):
        with _temp_database():
            scheduled_at = datetime.now(timezone.utc) + timedelta(days=2)
            updated_at = datetime(2026, 12, 4, tzinfo=timezone.utc)
            database.save_current_odds([
                (None, "football", scheduled_at, "Home", "Away",
                 "book", "Book", "total", 2.5, "over", 1.9, updated_at, None),
            ])
            # The same legacy quote must update, not duplicate.
            database.save_current_odds([
                (None, "football", scheduled_at, "Home", "Away",
                 "book", "Book", "total", 2.5, "over", 2.0, updated_at, None),
            ])

            self.assertEqual(len(database.get_upcoming_odds("football")), 1)

    def test_prune_stale_data_deletes_old_rows_from_both_tables(self):
        with _temp_database():
            old = datetime(2026, 12, 1, tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            updated_at = datetime(2026, 12, 4, tzinfo=timezone.utc)
            database.save_current_matches([
                ("old-1", "football", "АПЛ", old, "A", "B",
                 None, None, None, updated_at),
                ("new-1", "football", "АПЛ", now + timedelta(days=1),
                 "C", "D", None, None, None, updated_at),
            ])
            database.save_current_odds([
                ("old-1", "football", old, "A", "B",
                 "book", "Book", "moneyline", 0, "home", 2.0, updated_at, "АПЛ"),
                ("new-1", "football", now + timedelta(days=1), "C", "D",
                 "book", "Book", "moneyline", 0, "home", 2.0, updated_at, "АПЛ"),
            ])

            deleted = database.prune_stale_data(keep_days=2)

            self.assertEqual(deleted["current_matches"], 1)
            self.assertEqual(deleted["current_odds"], 1)
            self.assertEqual(
                [row["external_event_id"]
                 for row in database.get_upcoming_matches()],
                ["new-1"],
            )

    def test_collection_progress_round_trip(self):
        with _temp_database():
            self.assertEqual(database.get_last_collected_dates(), {})
            database.set_collected_through("hockey/nhl", date(2026, 12, 1))
            database.set_collected_through("hockey/nhl", date(2026, 12, 3))

            self.assertEqual(
                database.get_last_collected_dates(),
                {"hockey/nhl": date(2026, 12, 3)},
            )


class SourceHealthTests(unittest.TestCase):
    def setUp(self):
        source_health.reset()

    def tearDown(self):
        source_health.reset()

    def test_record_keeps_the_latest_event_per_source(self):
        ok_at = datetime(2026, 12, 5, 14, 2, tzinfo=timezone.utc)
        fail_at = datetime(2026, 12, 5, 13, 40, tzinfo=timezone.utc)

        source_health.record(source_health.ESPN, True, ok_at)
        source_health.record(source_health.DATABASE, False, fail_at)
        snapshot = source_health.snapshot()

        self.assertTrue(snapshot[source_health.ESPN]["ok"])
        self.assertEqual(
            snapshot[source_health.ESPN]["last_attempt"], ok_at
        )
        self.assertEqual(
            snapshot[source_health.ESPN]["last_success"], ok_at
        )
        self.assertFalse(snapshot[source_health.DATABASE]["ok"])
        self.assertEqual(
            snapshot[source_health.DATABASE]["last_attempt"], fail_at
        )
        self.assertIsNone(snapshot[source_health.DATABASE]["last_success"])

    def test_naive_moments_are_treated_as_utc(self):
        source_health.record(
            source_health.DATABASE, True, datetime(2026, 12, 5, 14, 0)
        )
        self.assertEqual(
            source_health.snapshot()[source_health.DATABASE]["last_attempt"],
            datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc),
        )

    def test_blank_sources_are_ignored(self):
        source_health.record("  ", True)
        self.assertEqual(source_health.snapshot(), {})

    def test_espn_failure_is_recorded_by_the_collector(self):
        class FailingSession:
            headers = {}

            def get(self, *args, **kwargs):
                raise espn_client.requests.ConnectionError("down")

        with patch.object(
            espn_client, "_throttle_request"
        ), patch.object(
            espn_client.time, "sleep"
        ):
            with self.assertRaises(RuntimeError):
                espn_client.fetch_events(
                    "hockey/nhl", date(2026, 12, 1), session=FailingSession()
                )

        self.assertFalse(source_health.snapshot()[source_health.ESPN]["ok"])

    def test_espn_success_is_recorded_by_the_collector(self):
        class OkSession:
            headers = {}

            def get(self, *args, **kwargs):
                response = Mock()
                response.status_code = 200
                response.json.return_value = {"events": []}
                return response

        espn_client.fetch_events(
            "hockey/nhl", date(2026, 12, 1), session=OkSession()
        )

        self.assertTrue(source_health.snapshot()[source_health.ESPN]["ok"])

    def test_match_results_are_inserted_in_one_conflict_safe_batch(self):
        cursor = Mock()
        cursor.rowcount = 1
        connection = Mock()
        connection.cursor.return_value = nullcontext(cursor)
        matches = [
            (
                "football", datetime(2026, 12, 1).date(),
                "Home", "Away", 2, 1, "home",
            ),
            (
                "hockey", datetime(2026, 12, 2).date(),
                "Team A", "Team B", 3, 2, "home", "NHL",
            ),
        ]

        with (
            patch.object(database, "get_connection", return_value=connection),
            patch.object(database, "clear_team_stats_cache") as clear_cache,
        ):
            self.assertEqual(database.add_match_results(matches), 1)

        cursor.executemany.assert_called_once()
        query, batch = cursor.executemany.call_args.args
        self.assertIn("ON CONFLICT", query)
        self.assertIn("DO NOTHING", query)
        self.assertEqual(batch, [
            (
                "football", "Unknown",
                datetime(2026, 12, 1, tzinfo=timezone.utc),
                "Home", "Away", 2, 1, "home",
            ),
            (
                "hockey", "NHL",
                datetime(2026, 12, 2, tzinfo=timezone.utc),
                "Team A", "Team B", 3, 2, "home",
            ),
        ])
        connection.commit.assert_called_once_with()
        clear_cache.assert_called_once_with()


class TeamRecentAndH2HTests(unittest.TestCase):
    def test_default_history_limit_is_ten_matches(self):
        import inspect
        default = inspect.signature(
            database.get_team_recent_and_h2h
        ).parameters["limit"].default
        self.assertEqual(default, 10)


    def test_query_returns_each_team_history_and_oriented_h2h(self):
        with _temp_database():
            database.add_match_results([
                ("football", date(2026, 12, 1), "Home FC", "Away", 2, 1, "home", "L"),
                ("football", date(2026, 12, 2), "Away", "Third", 3, 0, "home", "L"),
            ])

            history = database.get_team_recent_and_h2h(
                "football", "Home FC", "Away", limit=3
            )

        home_recent = history["home_recent"]
        away_recent = history["away_recent"]
        head_to_head = history["head_to_head"]

        # "Home FC" played only the first match, at home.
        self.assertEqual(len(home_recent), 1)
        self.assertEqual(home_recent[0]["team_side"], "home")
        self.assertEqual(home_recent[0]["home_score"], 2)

        # "Away" played both matches; the newest one comes first, at home.
        self.assertEqual(len(away_recent), 2)
        self.assertEqual(away_recent[0]["team_side"], "home")
        self.assertEqual(away_recent[0]["match_date"].date(), date(2026, 12, 2))
        self.assertEqual(away_recent[1]["team_side"], "away")

        # Only the mutual match counts as head-to-head.
        self.assertEqual(len(head_to_head), 1)
        self.assertTrue(head_to_head[0]["home_team_is_home"])

    def test_recent_match_result_is_relative_to_team_side(self):
        result_for_side = event_card.EventCardView._result_for_side

        self.assertEqual(result_for_side(2, 1, "home"), "W")
        self.assertEqual(result_for_side(2, 1, "away"), "L")
        self.assertEqual(result_for_side(1, 1, "away"), "D")


class DatabaseConnectionTests(unittest.TestCase):
    def test_file_connections_use_wal_journaling(self):
        with _temp_database():
            connection = database.get_connection()
            try:
                mode = connection.execute(
                    "PRAGMA journal_mode"
                ).fetchone()["journal_mode"]
                self.assertEqual(mode, "wal")
            finally:
                connection.close()

    def test_in_memory_database_is_shared_between_connections(self):
        with patch.dict(os.environ, {"BETTING_ADVISOR_DB": ":memory:"}):
            database.close_connection_pool()
            try:
                first = database.get_connection()
                first.execute("CREATE TABLE shared (value TEXT)")
                first.commit()
                first.close()

                second = database.get_connection()
                second.execute(
                    "INSERT INTO shared (value) VALUES ('x')"
                )
                second.commit()
                count = second.execute(
                    "SELECT COUNT(*) AS n FROM shared"
                ).fetchone()["n"]
                second.close()
            finally:
                database.close_connection_pool()

        self.assertEqual(count, 1)

    def test_close_connection_pool_resets_initialization_flag(self):
        with _temp_database():
            self.assertTrue(database._DB_INITIALIZED)
            database.close_connection_pool()
            self.assertFalse(database._DB_INITIALIZED)

    def test_get_connection_creates_missing_parent_directories(self):
        with TemporaryDirectory() as tmp:
            nested = str(Path(tmp) / "deep" / "nested" / "test.db")
            with patch.dict(os.environ, {"BETTING_ADVISOR_DB": nested}):
                connection = database.get_connection()
                try:
                    self.assertTrue(Path(nested).exists())
                finally:
                    connection.close()


class GUIWorkerLifecycleTests(unittest.TestCase):
    @staticmethod
    def _app_without_tk():
        return object.__new__(gui.BettingAdvisorApp)

    def test_load_data_ignores_duplicate_start_requests(self):
        app = self._app_without_tk()
        app._closing = False
        app._load_active = False
        app.btn_refresh = Mock()
        app.status_label = Mock()
        app.settings = {"enabled_leagues": None}
        with patch.object(gui.threading, "Thread") as thread_factory:
            app.load_data()
            app.load_data()

        thread_factory.assert_called_once()
        self.assertTrue(thread_factory.call_args.kwargs["daemon"])
        thread_factory.return_value.start.assert_called_once()

    def test_event_history_load_runs_in_background_and_queues_result(self):
        app = self._app_without_tk()
        app.event_history_queue = queue.Queue()
        app._event_history_workers = set()
        app._event_history_workers_lock = Lock()
        app._event_history_fetching = set()
        view = Mock()
        card = {
            "sport": "football",
            "home_team": "Home",
            "away_team": "Away",
        }
        history = {"home_recent": [], "away_recent": [], "head_to_head": []}

        with (
            patch.object(
                gui, "load_history_with_backfill", return_value=history
            ),
            patch.object(gui.threading, "Thread") as thread_factory,
        ):
            gui.BettingAdvisorApp._load_event_history(
                app, "event-1", view, card
            )
            worker = thread_factory.call_args.kwargs["target"]
            with patch.object(
                gui.threading,
                "current_thread",
                return_value=thread_factory.return_value,
            ):
                worker()

        self.assertTrue(thread_factory.call_args.kwargs["daemon"])
        self.assertEqual(
            app.event_history_queue.get_nowait(),
            ("event-1", view, history, None),
        )
        self.assertFalse(app._event_history_workers)

    def test_pool_close_waits_for_event_history_workers(self):
        app = self._app_without_tk()
        app._worker_thread = None
        app._event_history_workers = {Mock()}
        worker = next(iter(app._event_history_workers))
        worker.is_alive.return_value = True
        app._event_history_workers_lock = Lock()
        app._close_pool_once = Mock()

        gui.BettingAdvisorApp._close_pool_if_idle(app)

        app._close_pool_once.assert_not_called()
        worker.is_alive.return_value = False
        gui.BettingAdvisorApp._close_pool_if_idle(app)
        app._close_pool_once.assert_called_once_with()

    def test_close_cancels_worker_without_joining_or_closing_pool_early(self):
        app = self._app_without_tk()
        app._closing = False
        app._worker_thread = Mock()
        app._worker_thread.is_alive.return_value = True
        app._pool_closed = False
        app._cancel_event = Event()
        app.destroy = Mock()
        app._close_pool_once = Mock()

        gui.BettingAdvisorApp._close_application(app)

        self.assertTrue(app._cancel_event.is_set())
        app._worker_thread.join.assert_not_called()
        app._close_pool_once.assert_not_called()
        app.destroy.assert_called_once()

    def test_close_without_worker_closes_pool_off_the_ui_thread(self):
        app = self._app_without_tk()
        app._closing = False
        app._cancel_event = Event()
        app._worker_thread = None
        app._pool_closed = False
        app.destroy = Mock()
        pool_closed = Event()

        def close_pool():
            pool_closed.set()

        app._close_pool_once = close_pool

        gui.BettingAdvisorApp._close_application(app)

        # The window is destroyed immediately; the pool is closed on a
        # background thread so a stuck connection cannot freeze the UI.
        app.destroy.assert_called_once()
        self.assertTrue(pool_closed.wait(timeout=5))

    def test_cancelled_worker_closes_pool_when_it_exits(self):
        app = self._app_without_tk()
        app._closing = True
        app._cancel_event = Event()
        app._cancel_event.set()
        app._pool_close_lock = Lock()
        app._pool_closed = False
        app.results_queue = queue.Queue()

        with patch.object(gui, "close_connection_pool") as close_pool:
            gui.BettingAdvisorApp.process_data(app)

        close_pool.assert_called_once_with()
        self.assertTrue(app._pool_closed)
        self.assertTrue(app.results_queue.empty())

    def test_refresh_updates_open_event_cards_after_data_reload(self):
        app = self._app_without_tk()
        app._closing = False
        app.current_page = "matches"
        app.results_queue = queue.Queue()
        app.favorites = set()
        app.show_favorites = False
        event_key = ("football", "event-1")
        refreshed_cards = {event_key: {"markets": []}}
        app.results_queue.put((
            "success",
            ([], [], refreshed_cards, "loaded", {}),
        ))
        refresh_card = Mock()
        app.open_event_card_widgets = {
            event_key: {"refresh": refresh_card},
        }
        app._recalculate_cached_predictions = Mock()
        app._render_sidebar = Mock()
        app._render_rows = Mock()
        app._update_kpi_cards = Mock()
        app.status_label = Mock()
        app.tree = Mock()
        app.tree.get_children.return_value = []
        app.btn_refresh = Mock()
        app.after = Mock()

        gui.BettingAdvisorApp._poll_results(app)

        self.assertIs(app.event_cards, refreshed_cards)
        app._update_kpi_cards.assert_called_once_with({})
        refresh_card.assert_called_once()

    def test_double_click_opens_card_for_the_double_clicked_row(self):
        app = self._app_without_tk()
        app.tree = Mock()
        app.tree.identify_row.return_value = "row-1"
        app.tree_item_to_event = {"row-1": ("football", "event-1")}
        app._open_event_card = Mock()

        event = Mock()
        event.y = 42
        gui.BettingAdvisorApp._open_selected_event(app, event)

        app.tree.identify_row.assert_called_once_with(42)
        app._open_event_card.assert_called_once_with(("football", "event-1"))

    def test_double_click_outside_rows_opens_nothing(self):
        app = self._app_without_tk()
        app.tree = Mock()
        app.tree.identify_row.return_value = ""
        app.tree_item_to_event = {}
        app._open_event_card = Mock()

        event = Mock()
        event.y = 5
        gui.BettingAdvisorApp._open_selected_event(app, event)

        app._open_event_card.assert_not_called()

    def test_open_event_card_caches_view_before_history_load(self):
        app = self._app_without_tk()
        event_key = ("football", "event-1")
        card = {"sport": "football", "markets": []}
        app.event_cards = {event_key: card}
        app.event_windows = {}
        app.event_card_views = {}
        app._load_event_history = Mock()

        with patch.object(gui, "EventCardView") as view_factory:
            app._open_event_card(event_key)

        view = view_factory.return_value
        self.assertIs(app.event_card_views.get(event_key), view)
        app._load_event_history.assert_called_once_with(event_key, view, card)

    def test_show_matches_resets_settings_highlight(self):
        app = self._app_without_tk()
        app.current_page = "settings"
        app.settings_view = Mock()
        app.accuracy_view = Mock()
        app.journal_view = Mock()
        app.performance_view = Mock()
        app.matches_view = Mock()
        app._render_sidebar = Mock()

        gui.BettingAdvisorApp._show_matches(app)

        self.assertEqual(app.current_page, "matches")
        app._render_sidebar.assert_called_once_with()

    def test_worker_failure_is_logged_with_traceback(self):
        app = self._app_without_tk()
        app.settings = {"strategy_mode": "balanced"}
        app.results_queue = queue.Queue()

        with (
            patch.object(gui, "init_db", return_value=False),
            patch.object(gui.logger, "exception") as log_exception,
        ):
            gui.BettingAdvisorApp.process_data(app)

        log_exception.assert_called_once()
        self.assertIn(
            "Fatal", log_exception.call_args.args[0]
        )
        status, message = app.results_queue.get_nowait()
        self.assertEqual(status, "error")
        self.assertIn("подготовить таблицы", message)

    def test_poll_results_keeps_rescheduling_after_delivery_errors(self):
        app = self._app_without_tk()
        app._closing = False
        app.event_history_queue = None
        app.results_queue = Mock()
        app.results_queue.get_nowait.return_value = ("success", None)
        app.after = Mock()

        with self.assertRaises(TypeError):
            gui.BettingAdvisorApp._poll_results(app)

        # The polling loop must survive any exception in the delivery
        # path, otherwise the refresh button stays disabled forever.
        app.after.assert_called_once_with(100, app._poll_results)


class GUIRenderingOptimizationTests(unittest.TestCase):
    class FakeTree:
        def __init__(self):
            self.items = {}
            self.order = []
            self.next_id = 0
            self.insert_count = 0
            self.delete_count = 0
            self.update_count = 0
            self.move_count = 0

        def get_children(self):
            return tuple(self.order)

        def insert(self, parent, index, values, tags):
            self.next_id += 1
            self.insert_count += 1
            item = f"item-{self.next_id}"
            self.items[item] = (values, tags)
            self.order.append(item)
            return item

        def item(self, item, values, tags):
            self.update_count += 1
            self.items[item] = (values, tags)

        def delete(self, item):
            self.delete_count += 1
            self.items.pop(item)
            self.order.remove(item)

        def move(self, item, parent, index):
            self.move_count += 1
            self.order.remove(item)
            self.order.insert(index, item)

        def index(self, item):
            return self.order.index(item)

    def test_table_refresh_reuses_existing_tree_items(self):
        row = BettingLineFilterTests._row(
            "event-1", "moneyline", 0.6, odds=2.0
        )
        tree = self.FakeTree()
        app = SimpleNamespace(
            display_rows=[row],
            selected_league=None,
            market_filter=SimpleNamespace(get=lambda: "Все рынки"),
            only_bets=SimpleNamespace(get=lambda: False),
            only_top_one=SimpleNamespace(get=lambda: False),
            settings={"min_odds": 1.3},
            sort_mode="model_prob",
            sort_descending=True,
            tree=tree,
            tree_item_to_event={},
            _tree_item_to_row_key={},
            _tree_row_state={},
        )

        gui.BettingAdvisorApp._render_rows(app)
        first_item = tree.order[0]
        initial_move_count = tree.move_count
        app.display_rows = [filters.refresh_display_row(
            row,
            {
                "model_prob": 0.7,
                "market_prob": 0.55,
                "odds": 2.1,
                "ev": 0.2,
                "verdict": "Поставить",
                "outcome": "Updated outcome",
            },
        )]
        gui.BettingAdvisorApp._render_rows(app)

        self.assertEqual(tree.insert_count, 1)
        self.assertEqual(tree.delete_count, 0)
        self.assertEqual(tree.update_count, 1)
        self.assertEqual(tree.order, [first_item])
        self.assertEqual(tree.move_count, initial_move_count)
        self.assertEqual(
            tree.items[first_item][0][3],
            "Updated outcome",
        )

    def test_kpi_cards_aggregate_schedule_signals_accuracy_and_roi(self):
        values = [Mock() for _ in range(4)]
        frames = [Mock() for _ in range(4)]
        app = SimpleNamespace(
            kpi_cards=[
                {"value": value, "frame": frame}
                for value, frame in zip(values, frames)
            ],
            theme_colors={
                "card": "card",
                "border": "border",
            },
            matches=[{}, {}, {}, {}],
            display_rows=[
                BettingLineFilterTests._row(
                    "signal-1", "moneyline", 0.6,
                    verdict="✅ СТАВИТЬ", odds=2.0,
                ),
                BettingLineFilterTests._row(
                    "other-market", "total", 0.7,
                    verdict="✅ СТАВИТЬ", odds=2.0,
                ),
                BettingLineFilterTests._row(
                    "skip", "moneyline", 0.5,
                    verdict="⏭ ПРОПУСТИТЬ", odds=2.0,
                ),
            ],
            selected_league=None,
            market_filter=SimpleNamespace(get=lambda: "Исходы и форы"),
            only_bets=SimpleNamespace(get=lambda: False),
            only_top_one=SimpleNamespace(get=lambda: False),
            settings={"min_odds": 1.3},
            sort_mode="model_prob",
            sort_descending=True,
            show_favorites=False,
            prediction_summaries={
                "football": {
                    "wins": 6, "losses": 4, "pushes": 2,
                    "settled": 12, "roi": 20.0,
                },
                "hockey": {
                    "wins": 2, "losses": 3, "pushes": 0,
                    "settled": 5, "roi": -10.0,
                },
            },
        )

        gui.BettingAdvisorApp._update_kpi_cards(app)

        self.assertEqual(
            [value.configure.call_args.kwargs["text"] for value in values],
            ["4", "1", "53.3%", "+11.2%"],
        )

    def test_table_hover_adds_and_removes_only_the_hover_tag(self):
        class HoverTree:
            def __init__(self):
                self.tags = {"item": ("positive",)}

            def identify_row(self, _y):
                return "item"

            def exists(self, item):
                return item in self.tags

            def item(self, item, option=None, **kwargs):
                if "tags" in kwargs:
                    self.tags[item] = kwargs["tags"]
                if option == "tags":
                    return self.tags[item]

        app = SimpleNamespace(
            tree=HoverTree(),
            _hovered_tree_item=None,
        )
        app._clear_tree_hover = lambda: (
            gui.BettingAdvisorApp._clear_tree_hover(app)
        )

        gui.BettingAdvisorApp._on_tree_hover(
            app, SimpleNamespace(y=12)
        )
        self.assertEqual(app.tree.tags["item"], ("positive", "row_hover"))

        gui.BettingAdvisorApp._clear_tree_hover(app)
        self.assertEqual(app.tree.tags["item"], ("positive",))

    def test_deposit_refresh_is_debounced_for_300_milliseconds(self):
        view = object.__new__(event_card.EventCardView)
        view.window = Mock()
        view.window.after.return_value = "next-refresh"
        view._pending_refresh = "previous-refresh"
        view.refresh = Mock()

        view._schedule_refresh("variable", "", "write")
        view.window.after_cancel.assert_called_once_with("previous-refresh")
        view.window.after.assert_called_once_with(
            300, view._run_pending_refresh
        )
        self.assertEqual(view._pending_refresh, "next-refresh")

        view._run_pending_refresh()

        self.assertIsNone(view._pending_refresh)
        view.refresh.assert_called_once_with()

    def test_market_selection_updates_advice_for_that_market(self):
        market = {
            "market_type": "total",
            "market_line": 2.5,
            "selection": "over",
            "bookmaker": "TestBook",
        }
        view = object.__new__(event_card.EventCardView)
        view._updating_market_tree = False
        view.market_tree = Mock()
        view.market_tree.selection.return_value = ("market-row",)
        view._market_by_item = {"market-row": market}
        view._selected_market_key = None
        view._update_advice = Mock()
        view._parse_deposit = Mock(return_value=1000)
        view.deposit_var = Mock()
        view.deposit_var.get.return_value = "1000"

        view._on_market_select()

        self.assertEqual(
            view._selected_market_key,
            ("total", 2.5, "over", "TestBook"),
        )
        view._update_advice.assert_called_once_with(market, 1000)

    def test_event_card_favorite_button_reflects_match_state(self):
        match = {
            "sport": "football",
            "match_date": datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
            "home_team": "Chelsea",
            "away_team": "Liverpool",
        }
        key = filters.favorite_match_key(
            "football",
            match["match_date"],
            "Chelsea",
            "Liverpool",
        )
        view = object.__new__(event_card.EventCardView)
        view.app = SimpleNamespace(
            favorites={key},
            theme_colors={"favorite": "gold", "text": "white"},
            event_cards={},
            _toggle_favorite_match=Mock(),
        )
        view.event_key = ("football", "event-1")
        view.initial_card = match
        view.favorite_button = Mock()

        view.update_favorite_button()

        view.favorite_button.configure.assert_called_once_with(
            text="★ В избранном", text_color="gold"
        )
        view._toggle_favorite()
        view.app._toggle_favorite_match.assert_called_once_with(match)

    def test_analysis_summary_is_generated_lazily_and_cached_per_card(self):
        card = {
            "sport": "football",
            "home_team": "Chelsea",
            "away_team": "Liverpool",
            "markets": [],
        }
        view = object.__new__(event_card.EventCardView)
        view._analysis_cache_card = None
        view._analysis_cache_summary = None

        with patch.object(
            event_card,
            "generate_match_analysis_summary",
            return_value="Lazy analysis",
        ) as generate:
            self.assertEqual(view._analysis_summary(card), "Lazy analysis")
            self.assertEqual(view._analysis_summary(card), "Lazy analysis")

        generate.assert_called_once()

    def test_history_stats_counts_wins_draws_losses_per_team_side(self):
        matches = [
            {"home_score": 2, "away_score": 1, "team_side": "home"},
            {"home_score": 0, "away_score": 0, "team_side": "home"},
            {"home_score": 1, "away_score": 3, "team_side": "home"},
            {"home_score": 1, "away_score": 1, "team_side": "away"},
            {"home_score": 2, "away_score": 0, "team_side": "away"},
        ]

        self.assertEqual(
            event_card.EventCardView._history_stats(matches), (1, 2, 2)
        )
        self.assertEqual(
            event_card.EventCardView._history_stats([]), (0, 0, 0)
        )

    @unittest.skipIf(
        sys.platform == "darwin" and os.environ.get("CI") == "true",
        "Headless macOS runner has no WindowServer",
    )
    @unittest.skipUnless(TK_AVAILABLE, "Tk display is not available")
    def test_event_card_renders_team_history_in_both_themes(self):
        """Building a card with real history must not raise TclError.

        tk.Canvas and its items accept only single hex colors; a CTk
        (light, dark) tuple previously crashed with
        ``invalid color name "#FFFFFF #141822"``.
        """
        history = {
            "home_recent": [
                {
                    "match_date": datetime(2026, 12, 1, 18, tzinfo=timezone.utc),
                    "home_team": "Chelsea",
                    "away_team": "Arsenal",
                    "home_score": 2,
                    "away_score": 1,
                    "team_side": "home",
                },
                {
                    "match_date": datetime(2026, 11, 24, 18, tzinfo=timezone.utc),
                    "home_team": "Everton",
                    "away_team": "Chelsea",
                    "home_score": 1,
                    "away_score": 1,
                    "team_side": "away",
                },
                {
                    "match_date": datetime(2026, 11, 17, 18, tzinfo=timezone.utc),
                    "home_team": "Chelsea",
                    "away_team": "Brighton",
                    "home_score": 0,
                    "away_score": 3,
                    "team_side": "home",
                },
            ],
            "away_recent": [
                {
                    "match_date": datetime(2026, 12, 2, 20, tzinfo=timezone.utc),
                    "home_team": "Liverpool",
                    "away_team": "Manchester City",
                    "home_score": 3,
                    "away_score": 3,
                    "team_side": "home",
                },
                {
                    "match_date": datetime(2026, 11, 25, 20, tzinfo=timezone.utc),
                    "home_team": "Liverpool",
                    "away_team": "Newcastle",
                    "home_score": 1,
                    "away_score": 0,
                    "team_side": "home",
                },
            ],
            "head_to_head": [],
        }
        card = {
            "sport": "football",
            "home_team": "Chelsea",
            "away_team": "Liverpool",
            "league_name": "League",
            "match_date": datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
            "markets": [],
            "analysis_summary": "Static analysis text.",
        }

        for theme_label in ("Light", "Dark"):
            with self.subTest(theme=theme_label):
                ui_theme.ctk.set_appearance_mode(theme_label)
                root = ui_theme.ctk.CTk()
                root.withdraw()
                # EventCardView builds a CTkToplevel on its `app`, so the
                # fake app must be the real Tk root plus the attributes
                # the card reads.
                root.event_windows = {}
                root.open_event_card_widgets = {}
                root.event_card_views = {}
                root.event_cards = {}
                root.settings = {
                    "deposit": 5000,
                    "strategy_mode": "balanced",
                }
                root.favorites = set()
                root.theme_colors = ui_theme.THEME_COLORS
                try:
                    view = event_card.EventCardView(
                        root, ("football", "event-1"), card
                    )
                    view.set_team_history(history)
                    root.update_idletasks()
                    root.update()
                    self.assertEqual(len(view._history_donuts), 2)
                    self.assertEqual(len(view._recent_rows), 5)
                finally:
                    root.destroy()
        ui_theme.ctk.set_appearance_mode("Light")

    def test_refresh_marks_event_missing_from_updated_line(self):
        card = {
            "sport": "football",
            "home_team": "Chelsea",
            "away_team": "Liverpool",
            "league_name": "League",
            "match_date": datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
            "markets": [],
        }
        view = object.__new__(event_card.EventCardView)
        view.app = SimpleNamespace(event_cards={})
        view.event_key = ("football", "event-1")
        view.initial_card = card
        view._pending_refresh = None
        view.title_label = Mock()
        view.secondary_label = Mock()
        view.missing_event_label = Mock()
        view.analysis_heading = Mock()
        view.analysis_label = Mock()
        view.update_favorite_button = Mock()
        view._analysis_summary = Mock(return_value="Analysis")
        view._update = Mock()

        view.refresh()

        view.missing_event_label.configure.assert_called_once_with(
            text="⚠ Событие исчезло из линии после обновления."
        )
        view.missing_event_label.pack.assert_called_once()
        view._update.assert_called_once_with(card)

    def test_main_table_context_menu_has_match_favorite_action(self):
        match = {
            "sport": "football",
            "match_date": datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
            "home_team": "Chelsea",
            "away_team": "Liverpool",
        }
        menu = Mock()
        app = SimpleNamespace(
            tree=Mock(),
            tree_item_to_event={"item": ("football", "event-1")},
            event_cards={("football", "event-1"): match},
            favorites=set(),
            _toggle_favorite_match=Mock(),
        )
        app.tree.identify_row.return_value = "item"
        event = SimpleNamespace(y=15, x_root=200, y_root=300)

        with patch.object(gui, "Menu", return_value=menu):
            result = gui.BettingAdvisorApp._show_match_context_menu(
                app, event
            )

        self.assertEqual(result, "break")
        self.assertEqual(
            menu.add_command.call_args.kwargs["label"],
            "Добавить в избранное",
        )
        menu.add_command.call_args.kwargs["command"]()
        app._toggle_favorite_match.assert_called_once_with(match)

    _THEME_COLORS = {
        "positive": "green",
        "positive_badge": "green-tint",
        "negative": "red",
        "negative_badge": "red-tint",
        "unpriced": "gray",
        "unpriced_badge": "gray-tint",
        "accent": "accent",
        "warning": "amber",
        "hero": "hero",
        "hero_border": "hero-border",
        "hero_text": "hero-text",
        "table": "table",
        "border": "border",
        "card": "card",
        "text": "text",
        "muted": "muted",
    }

    def _advice_view(self):
        """View with the v5.8.0 advice widgets mocked for _render_advice."""
        view = object.__new__(event_card.EventCardView)
        view.app = SimpleNamespace(
            settings={"strategy_mode": "balanced"},
            theme_colors={
                key: (value, value)
                for key, value in self._THEME_COLORS.items()
            },
        )
        view._advice_status_tag = "unpriced"
        view._advice_ev_positive = False
        view._advice_probs = {"model": None, "market": None}
        view.advice_status = Mock()
        view.advice_outcome = Mock()
        view.advice_win_condition = Mock()
        view.advice_prob_model = Mock()
        view.advice_prob_market = Mock()
        view.advice_prob_canvas = Mock()
        view.advice_prob_canvas.winfo_width.return_value = 180
        view.advice_edge = Mock()
        view.advice_ev = Mock()
        view.advice_ev_explanation = Mock()
        view.advice_stake = Mock()
        view.advice_kelly = Mock()
        view.advice_note = Mock()
        view.advice_frame = Mock()
        view.advice_title = Mock()
        view.advice_factors_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view.advice_reliability_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view.advice_confident_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view.advice_doubts_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view.advice_stake_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view._draw_probability_bar = Mock()
        return view

    def test_selected_market_stake_is_shown_as_percent_of_deposit(self):
        view = self._advice_view()
        market = {
            "market_type": "total",
            "market_line": 2.5,
            "selection": "over",
            "outcome": "Тотал больше 2.5",
            "model_prob": 0.6,
            "odds": 2.0,
            "ev": 0.2,
            "bookmaker": "TestBook",
        }

        view._update_advice(market, 10000)

        # balanced: 0.25 kelly × EV 20% / (2.0 − 1) = 5.00%, capped at 5%.
        view.advice_stake.configure.assert_any_call(
            text="Рекомендуемая ставка: 500 ₽ (5.00% от банка)"
        )

    def test_event_advice_shows_verdict_and_market_metrics_as_badges(self):
        view = self._advice_view()
        market = {
            "market_type": "moneyline",
            "market_line": 0,
            "selection": "home",
            "outcome": "Победа хозяев",
            "verdict": "✅ СТАВИТЬ",
            "odds": 2.1,
            "model_prob": 0.6,
            "market_prob": 0.5,
            "ev": 0.12,
            "bookmaker": "TestBook",
            "last_updated_at": datetime.now(timezone.utc),
        }
        reliability = {
            "sample_count": 120,
            "brier": 0.19,
            "ece": 0.03,
            "calibration_status": "активный stacking",
            "uncertainty": None,
            "uncertainty_pp": 3.0,
        }

        with patch.object(
            predictor, "_default_reliability_loader",
            return_value=reliability,
        ):
            view._update_advice(market, 10000)

        view.advice_status.configure.assert_any_call(text="VALUE")
        view.advice_prob_model.configure.assert_any_call(
            text="Модель  60.0%"
        )
        view.advice_prob_market.configure.assert_any_call(
            text="Рынок (без маржи)  50.0%"
        )
        view.advice_edge.configure.assert_any_call(
            text="+10.0 п.п.", text_color=("green", "green")
        )
        view.advice_ev.configure.assert_any_call(
            text="EV  +12.0%", text_color=("green", "green")
        )
        view.advice_frame.configure.assert_any_call(
            fg_color=("hero", "hero"), border_color=("hero-border", "hero-border")
        )
        self.assertEqual(view._advice_status_tag, "positive")

    def test_non_bet_advice_uses_neutral_card_background(self):
        view = self._advice_view()
        market = {
            "market_type": "moneyline",
            "market_line": 0,
            "selection": "home",
            "outcome": "Пропустить",
            "verdict": "⏭ ПРОПУСТИТЬ",
            "status_tag": "negative",
            "odds": 2.0,
            "model_prob": 0.4,
            "market_prob": 0.6,
            "ev": -0.1,
            "bookmaker": "TestBook",
            "last_updated_at": datetime.now(timezone.utc),
        }

        view._update_advice(market, 1000)

        view.advice_status.configure.assert_any_call(text="НЕТ СТАВКИ")
        view.advice_frame.configure.assert_any_call(
            fg_color=("table", "table"), border_color=("border", "border")
        )
        market.update({
            "outcome": "Нет оценки",
            "verdict": "⚠ НЕДОСТАТОЧНО ДАННЫХ",
            "status_tag": "unpriced",
            "odds": None,
            "model_prob": None,
            "ev": None,
        })
        view._update_advice(market, 1000)

        view.advice_frame.configure.assert_any_call(
            fg_color=("table", "table"), border_color=("border", "border")
        )
        self.assertEqual(view._advice_status_tag, "negative")

    def test_market_table_diff_updates_rows_and_preserves_scroll(self):
        class FakeMarketTree:
            def __init__(self, values):
                self.rows = {"existing": values}
                self.order = ["existing"]
                self.insert_count = 0
                self.delete_count = 0
                self.selection = ()
                self.scroll_position = (0.25, 0.75)
                self.restored_scroll = None

            def yview(self):
                return self.scroll_position

            def yview_moveto(self, fraction):
                self.restored_scroll = fraction

            def get_children(self):
                return tuple(self.order)

            def insert(self, _parent, _index, values, tags=None):
                self.insert_count += 1
                item = f"new-{self.insert_count}"
                self.rows[item] = values
                self.order.append(item)
                return item

            def item(self, item, option=None, **kwargs):
                if "values" in kwargs:
                    self.rows[item] = kwargs["values"]
                if "tags" in kwargs:
                    self.tags = getattr(self, "tags", {})
                    self.tags[item] = kwargs["tags"]
                if option == "values":
                    return self.rows[item]
                if option == "tags":
                    return (getattr(self, "tags", {}) or {}).get(item, ())
                return {"values": self.rows[item]}

            def delete(self, item):
                self.delete_count += 1
                del self.rows[item]
                self.order.remove(item)

            def index(self, item):
                return self.order.index(item)

            def move(self, item, _parent, index):
                self.order.remove(item)
                self.order.insert(index, item)

            def selection_set(self, item):
                self.selection = (item,)

            def focus(self, _item):
                pass

        main_market = {
            "market_type": "moneyline",
            "market_line": 0,
            "selection": "home",
            "bookmaker": "Book",
        }
        old_market = {
            "market_type": "total",
            "market_line": 2.5,
            "selection": "over",
            "bookmaker": "Book",
            "outcome": "Old total",
            "model_prob": 0.55,
            "odds": 1.9,
            "ev": 0.04,
        }
        updated_market = {
            **old_market,
            "outcome": "Updated total",
            "model_prob": 0.6,
            "odds": 2.0,
            "ev": 0.1,
        }
        new_market = {
            "market_type": "spread",
            "market_line": 1.5,
            "selection": "away",
            "bookmaker": "Book",
            "outcome": "Handicap",
            "model_prob": 0.52,
            "odds": 2.1,
            "ev": 0.03,
        }
        tree = FakeMarketTree(("Old total", "1.90", "55.0%", "+4.0%", "—"))
        view = object.__new__(event_card.EventCardView)
        view.app = SimpleNamespace(
            settings={"strategy_mode": "balanced"},
        )
        view.deposit_var = Mock()
        view.deposit_var.get.return_value = "1000"
        view.market_tree = tree
        view._market_by_item = {"existing": old_market}
        view._selected_market_key = view._market_key(updated_market)
        view._updating_market_tree = False
        view._update_advice = Mock()
        view.empty_markets_label = Mock()
        view._format_rubles = event_card.EventCardView._format_rubles

        with (
            patch.object(
                event_card.EventCardView,
                "_choose_main_advice",
                return_value=main_market,
            ),
            patch.object(
                event_card,
                "recommended_kelly_fraction",
                return_value=0.01,
            ),
        ):
            view._update({
                "markets": [main_market, updated_market, new_market],
            })

        self.assertEqual(tree.insert_count, 1)
        self.assertEqual(tree.delete_count, 0)
        self.assertEqual(tree.order[0], "existing")
        self.assertEqual(tree.rows["existing"][0], "Updated total")
        self.assertEqual(tree.restored_scroll, 0.25)
        self.assertEqual(tree.selection, ("existing",))


    def test_sidebar_refresh_updates_existing_widgets(self):
        row = SimpleNamespace(
            row=Mock(),
            league_button=Mock(),
            count_label=Mock(),
            favorite_button=Mock(),
        )
        row.row.winfo_manager.return_value = "pack"
        section = {
            "sport": "football",
            "icon": "⚽",
            "leagues": (("Test League", "Test League"),),
            "header_button": Mock(),
            "arrow_label": Mock(),
            "count_label": Mock(),
            "content": Mock(),
            "empty_label": None,
            "rows": {"Test League": row.__dict__},
            "animating": False,
        }
        section["content"].winfo_manager.return_value = "pack"
        app = SimpleNamespace(
            all_matches_button=Mock(),
            favorites_button=Mock(),
            settings_button=Mock(),
            accuracy_button=Mock(),
            journal_button=Mock(),
            performance_button=Mock(),
            matches=[{"league_name": "Test League"}],
            selected_league="Test League",
            selected_sport=None,
            sidebar_collapsed=False,
            show_favorites=False,
            current_page="matches",
            theme_colors={
                "selected": "selected",
                "card": "card",
                "hover": "hover",
                "text": "text",
                "muted": "muted",
                "favorite": "favorite",
                "table_header": "header",
            },
            _sidebar_sections={"Test": section},
            section_expanded={"Test": True},
            favorites={
                ("football", "2026-12-05T12:00:00+00:00", "a", "b"),
                ("hockey", "2026-12-06T12:00:00+00:00", "c", "d"),
            },
            sidebar_scroll=Mock(),
        )

        gui.BettingAdvisorApp._render_sidebar(app)

        app.sidebar_scroll.winfo_children.assert_not_called()
        app.favorites_button.configure.assert_called_once_with(
            text="★ Избранное  ·  2",
            fg_color="transparent",
        )
        row.row.destroy.assert_not_called()
        row.league_button.configure.assert_called_once()
        row.favorite_button.configure.assert_not_called()

    def test_sidebar_favorites_action_filters_matches(self):
        app = object.__new__(gui.BettingAdvisorApp)
        app.selected_league = "NHL"
        app.show_favorites = False
        app._show_matches = Mock()
        app._render_sidebar = Mock()
        app._render_rows = Mock()

        gui.BettingAdvisorApp._select_favorites(app)

        self.assertIsNone(app.selected_league)
        self.assertTrue(app.show_favorites)
        app._show_matches.assert_called_once_with()
        app._render_sidebar.assert_called_once_with()
        app._render_rows.assert_called_once_with()

    def test_sidebar_theme_is_persisted_without_losing_favorites(self):
        favorite = (
            "football",
            "2026-12-05T12:00:00+00:00",
            "chelsea",
            "liverpool",
        )
        app = object.__new__(gui.BettingAdvisorApp)
        app.settings = {
            **predictor.DEFAULT_USER_SETTINGS,
            "favorite_matches": [list(favorite)],
        }
        app.favorites = {favorite}
        app._apply_theme = Mock()
        app.settings_status = Mock()
        with patch.object(
            gui,
            "save_user_settings",
            side_effect=lambda values: values,
        ) as save_settings:
            gui.BettingAdvisorApp._on_sidebar_theme_changed(app, "Тёмная")

        app._apply_theme.assert_called_once_with("dark")
        saved = save_settings.call_args.args[0]
        self.assertEqual(saved["theme"], "dark")
        self.assertEqual(saved["favorite_matches"], [list(favorite)])

    def test_toggling_match_favorite_persists_and_updates_views(self):
        app = object.__new__(gui.BettingAdvisorApp)
        app.settings = dict(predictor.DEFAULT_USER_SETTINGS)
        app.favorites = set()
        app.status_label = Mock()
        app._render_sidebar = Mock()
        app._render_rows = Mock()
        view = Mock()
        app.event_card_views = {"event": view}
        match = {
            "sport": "football",
            "match_date": datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
            "home_team": "Chelsea",
            "away_team": "Liverpool",
        }

        with patch.object(
            gui, "save_user_settings",
            side_effect=predictor.validate_user_settings,
        ) as save_settings:
            self.assertTrue(
                gui.BettingAdvisorApp._toggle_favorite_match(app, match)
            )
            key = filters.favorite_match_key(
                "football",
                match["match_date"],
                "Chelsea",
                "Liverpool",
            )
            self.assertEqual(app.favorites, {key})
            save_settings.assert_called_once()
            self.assertEqual(
                save_settings.call_args.args[0]["favorite_matches"],
                [list(key)],
            )
            view.update_favorite_button.assert_called_once_with()
            self.assertTrue(
                gui.BettingAdvisorApp._toggle_favorite_match(app, match)
            )

        self.assertEqual(app.favorites, set())
        self.assertEqual(save_settings.call_count, 2)

    def test_reconcile_removes_favorites_absent_from_schedule(self):
        # Даты относительные: жёстко зашитое «будущее» догоняет текущую
        # дату, и избранный матч начинает считаться устаревшим.
        now = datetime.now(timezone.utc)
        current_match = {
            "sport": "football",
            "match_date": now + timedelta(hours=1),
            "home_team": "Chelsea",
            "away_team": "Liverpool",
        }
        stale_key = filters.favorite_match_key(
            "hockey",
            now - timedelta(days=2),
            "Rangers",
            "Bruins",
        )
        future_key = filters.favorite_match_key(
            "basketball",
            now + timedelta(days=1),
            "Celtics",
            "Lakers",
        )
        current_key = filters.favorite_match_key(
            "football",
            current_match["match_date"],
            "Chelsea",
            "Liverpool",
        )
        app = object.__new__(gui.BettingAdvisorApp)
        app.settings = dict(predictor.DEFAULT_USER_SETTINGS)
        app.favorites = {current_key, stale_key, future_key}

        with patch.object(
            gui, "save_user_settings",
            side_effect=predictor.validate_user_settings,
        ) as save_settings:
            warning = gui.BettingAdvisorApp._reconcile_favorites(
                app, [current_match]
            )

        self.assertIsNone(warning)
        self.assertEqual(app.favorites, {current_key, future_key})
        self.assertEqual(
            save_settings.call_args.args[0]["favorite_matches"],
            [list(key) for key in sorted({current_key, future_key})],
        )

    def test_reconcile_survives_corrupted_favorite_dates(self):
        current_match = {
            "sport": "football",
            "match_date": datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
            "home_team": "Chelsea",
            "away_team": "Liverpool",
        }
        current_key = filters.favorite_match_key(
            "football",
            current_match["match_date"],
            "Chelsea",
            "Liverpool",
        )
        broken_key = ("hockey", "not-a-date", "Rangers", "Bruins")
        naive_past_key = (
            "basketball", "2020-01-01T12:00:00", "Celtics", "Lakers",
        )
        app = object.__new__(gui.BettingAdvisorApp)
        app.settings = dict(predictor.DEFAULT_USER_SETTINGS)
        app.favorites = {current_key, broken_key, naive_past_key}

        with patch.object(
            gui, "save_user_settings",
            side_effect=predictor.validate_user_settings,
        ) as save_settings:
            warning = gui.BettingAdvisorApp._reconcile_favorites(
                app, [current_match]
            )

        self.assertIsNone(warning)
        self.assertEqual(app.favorites, {current_key})
        save_settings.assert_called_once()

    def test_settings_save_preserves_favorites_and_applies_to_open_cards(self):
        favorite = [
            "football",
            "2026-12-05T12:00:00+00:00",
            "chelsea",
            "liverpool",
        ]
        app = object.__new__(gui.BettingAdvisorApp)
        app.settings = {
            **predictor.DEFAULT_USER_SETTINGS,
            "favorite_matches": [favorite],
        }
        app.settings_deposit_entry = Mock()
        app.settings_deposit_entry.get.return_value = "8500"
        app.min_odds_entry = Mock()
        app.min_odds_entry.get.return_value = "1.45"
        app.strategy_selector = Mock()
        app.strategy_selector.get.return_value = "Консервативный"
        app.auto_refresh_var = Mock()
        app.auto_refresh_var.get.return_value = True
        app.theme_selector = Mock()
        app.theme_selector.get.return_value = "Светлая"
        app.league_checkboxes = {
            code: Mock(get=lambda checked=True: checked)
            for code in espn_client.ESPN_LEAGUES
        }
        app.favorites = {tuple(favorite)}
        app.open_event_card_widgets = {
            "event": {"deposit_var": Mock(), "refresh": Mock()}
        }
        app._apply_theme = Mock()
        app._recalculate_cached_predictions = Mock()
        app._update_kpi_cards = Mock()
        app._render_rows = Mock()
        app.settings_status = Mock()
        app.theme_colors = {"positive": "green", "negative": "red"}

        with patch.object(
            gui, "save_user_settings",
            side_effect=predictor.validate_user_settings,
        ) as save_settings:
            gui.BettingAdvisorApp._save_settings(app)

        saved = save_settings.call_args.args[0]
        self.assertEqual(saved["favorite_matches"], [favorite])
        self.assertEqual(app.settings["deposit"], 8500.0)
        self.assertEqual(app.settings["strategy_mode"], "conservative")
        self.assertEqual(app.settings["min_odds"], 1.45)
        self.assertTrue(app.settings["auto_refresh_on_start"])
        self.assertEqual(app.settings["theme"], "light")
        app.open_event_card_widgets["event"]["deposit_var"].set.assert_called_once_with(
            "8500.0"
        )
        app.open_event_card_widgets["event"]["refresh"].assert_called_once()
        app._update_kpi_cards.assert_not_called()
        app._render_rows.assert_called_once_with()

    def test_settings_reject_non_finite_deposit_and_minimum_odds(self):
        for field, value in (
            ("deposit", "NaN"),
            ("deposit", "Inf"),
            ("min_odds", "NaN"),
            ("min_odds", "-Infinity"),
        ):
            with self.subTest(field=field, value=value):
                app = object.__new__(gui.BettingAdvisorApp)
                app.settings_deposit_entry = Mock()
                app.settings_deposit_entry.get.return_value = (
                    value if field == "deposit" else "1000"
                )
                app.min_odds_entry = Mock()
                app.min_odds_entry.get.return_value = (
                    value if field == "min_odds" else "1.5"
                )
                app.settings_status = Mock()
                app.theme_colors = {"negative": "red"}

                with patch.object(gui, "save_user_settings") as save_settings:
                    gui.BettingAdvisorApp._save_settings(app)

                save_settings.assert_not_called()
                app.settings_status.configure.assert_called_once()
                self.assertIn(
                    "конечным числом",
                    app.settings_status.configure.call_args.kwargs["text"],
                )


class SchemaMigrationTests(unittest.TestCase):
    def test_init_creates_every_table_and_records_version_nine(self):
        with _temp_database() as db_path:
            connection = sqlite3.connect(db_path)
            try:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
                self.assertTrue({
                    "match_history",
                    "current_matches",
                    "current_odds",
                    "predictions_history",
                    "collection_progress",
                    "schema_version",
                } <= tables)

                columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(current_matches)"
                    )
                }
                # Migration 7: the event card links back to the source page.
                self.assertIn("event_url", columns)

                prediction_columns = {
                    row[1]
                    for row in connection.execute(
                        "PRAGMA table_info(predictions_history)"
                    )
                }
                # Migration 8: the market-aware ensemble columns.
                self.assertLessEqual(
                    {"raw_model_prob", "market_prob", "closing_odds",
                     "model_version"},
                    prediction_columns,
                )

                version = connection.execute(
                    "SELECT MAX(version) FROM schema_version"
                ).fetchone()[0]
                self.assertEqual(version, 13)
            finally:
                connection.close()

    def test_init_is_idempotent_and_keeps_stored_rows(self):
        with _temp_database():
            database.add_match_results([
                ("football", date(2026, 12, 1), "A", "B", 1, 0, "home", "L"),
            ])
            self.assertTrue(database.init_db())

            connection = sqlite3.connect(os.environ["BETTING_ADVISOR_DB"])
            try:
                rows = connection.execute(
                    "SELECT COUNT(*) FROM match_history"
                ).fetchone()[0]
                versions = connection.execute(
                    "SELECT COUNT(*) FROM schema_version"
                ).fetchone()[0]
            finally:
                connection.close()

            self.assertEqual(rows, 1)
            self.assertEqual(versions, 1)

    def test_newer_schema_version_is_refused(self):
        with _temp_database() as db_path:
            connection = sqlite3.connect(db_path)
            try:
                connection.execute("DELETE FROM schema_version")
                connection.execute(
                    "INSERT INTO schema_version (version) VALUES (99)"
                )
                connection.commit()
            finally:
                connection.close()

            self.assertFalse(database.init_db())


class TeamStatisticsCacheTests(unittest.TestCase):
    def setUp(self):
        database.clear_team_stats_cache()

    def tearDown(self):
        database.clear_team_stats_cache()

    def _seed_football_season(self):
        for index, (home, away, home_score, away_score) in enumerate([
            ("Alpha", "Beta", 2, 1),
            ("Beta", "Gamma", 0, 3),
            ("Gamma", "Alpha", 1, 1),
            ("Alpha", "Gamma", 3, 0),
            ("Beta", "Alpha", 1, 2),
            ("Gamma", "Beta", 2, 2),
        ]):
            database.add_match_results([
                (
                    "football", date(2026, 12, 1 + index % 5),
                    home, away, home_score, away_score,
                    "home" if home_score > away_score
                    else ("away" if away_score > home_score else "draw"),
                    "Test League",
                )
            ])

    def test_goal_statistics_query_is_cached_for_the_whole_league(self):
        with _temp_database():
            self._seed_football_season()
            misses_after_first = None

            first = predictor.get_score_probability_matrix(
                "football", "Alpha", "Beta", "Test League"
            )
            misses_after_first = (
                database._load_team_goal_stats.cache_info().misses
            )
            second = predictor.get_score_probability_matrix(
                "football", "Alpha", "Gamma", "Test League"
            )

            self.assertIsNotNone(first)
            self.assertIsNotNone(second)
            # One aggregate load feeds every team pair of the league.
            self.assertEqual(misses_after_first, 1)
            self.assertEqual(
                database._load_team_goal_stats.cache_info().misses, 1
            )
            self.assertEqual(
                database._load_team_goal_stats.cache_info().hits, 1
            )

    def test_score_matrix_bundle_is_cached_until_stats_change(self):
        with _temp_database():
            self._seed_football_season()
            predictor.clear_score_matrix_cache()

            first = predictor._score_matrix_bundle(
                "football", "Alpha", "Beta", "Test League"
            )
            second = predictor._score_matrix_bundle(
                "football", "Alpha", "Beta", "Test League"
            )
            self.assertIsNotNone(first)
            self.assertIs(first, second)

            # New saved results bump the stats generation: the bundle is
            # rebuilt instead of being reused from the stale cache.
            database.add_match_results([
                (
                    "football", date(2026, 12, 6),
                    "Alpha", "Beta", 1, 0, "home", "Test League",
                )
            ])
            refreshed = predictor._score_matrix_bundle(
                "football", "Alpha", "Beta", "Test League"
            )
            self.assertIsNotNone(refreshed)
            self.assertIsNot(first, refreshed)

    def test_fighter_statistics_query_is_cached_for_the_whole_league(self):
        with _temp_database():
            database.add_match_results([
                ("ufc", date(2026, 12, 1), "Fighter A", "Fighter B", 1, 0, "home", "UFC"),
                ("ufc", date(2026, 12, 2), "Fighter A", "Fighter C", 1, 0, "home", "UFC"),
                ("ufc", date(2026, 12, 3), "Fighter B", "Fighter C", 0, 1, "away", "UFC"),
            ])

            first = database.get_team_win_stats(
                "ufc", "Fighter A", "Fighter B", "UFC"
            )
            second = database.get_team_win_stats(
                "ufc", "Fighter A", "Fighter C", "UFC"
            )

            self.assertIn("fighter b", first)
            self.assertEqual(first["fighter b"]["match_count"], 2)
            self.assertIn("fighter c", second)
            self.assertEqual(
                second["fighter c"]["wins"], 1
            )
            self.assertEqual(
                database._load_team_win_stats.cache_info().misses, 1
            )
            self.assertEqual(
                database._load_team_win_stats.cache_info().hits, 1
            )


class ThemeColorTests(unittest.TestCase):
    def test_theme_tokens_are_light_dark_pairs_and_resolve_for_ttk(self):
        self.assertTrue(all(
            isinstance(colors, tuple) and len(colors) == 2
            for colors in gui.THEME_COLORS.values()
        ))
        self.assertEqual(
            gui._theme_color("table", "light"),
            gui.THEME_COLORS["table"][0],
        )
        self.assertEqual(
            gui._theme_color("table", "dark"),
            gui.THEME_COLORS["table"][1],
        )
        self.assertEqual(gui._theme_color("main", "dark"), "#0B0D14")
        self.assertEqual(gui._theme_color("sidebar", "dark"), "#11131E")
        self.assertEqual(gui._theme_color("card", "dark"), "#161926")
        self.assertEqual(gui._theme_color("hover", "dark"), "#1E2233")
        self.assertEqual(gui._theme_color("border", "dark"), "#23273A")
        self.assertEqual(gui._theme_color("accent", "dark"), "#5B5CE6")
        self.assertEqual(gui._theme_color("positive", "dark"), "#34D399")
        self.assertEqual(gui._theme_color("main", "light"), "#F4F6FB")
        self.assertEqual(gui._theme_color("card", "light"), "#FFFFFF")
        self.assertEqual(gui._theme_color("border", "light"), "#E2E8F0")
        self.assertEqual(gui._theme_color("accent", "light"), "#5B5CE6")
        self.assertIs(gui.THEME_COLORS, ui_theme.THEME_COLORS)

    def test_theme_tokens_include_card_spacing_and_radii(self):
        self.assertEqual(ui_theme.SPACING["card"], 16)
        self.assertEqual(ui_theme.RADIUS["card"], 12)
        self.assertGreaterEqual(
            min(ui_theme.SPACING["card"], ui_theme.SPACING["section"]),
            16,
        )

    def test_font_sizes_convert_design_pixels_to_tk_points(self):
        self.assertEqual(ui_theme._tk_font_size(20), 20)
        self.assertEqual(ui_theme._tk_font_size(13), 13)
        with (
            patch.object(ui_theme.ctk, "CTkFont") as font_factory,
            patch.dict(ui_theme._font_cache, clear=True),
        ):
            first = ui_theme._font(20, "bold")
            second = ui_theme._font(20, "bold")

        # Fonts are cached per (size, weight): constructed once and
        # reused, since no caller ever reconfigures a shared font.
        font_factory.assert_called_once_with(
            family="Segoe UI",
            size=20,
            weight="bold",
        )
        self.assertIs(first, second)

    def test_tree_row_height_scales_from_design_dpi_to_windows_dpi(self):
        class FakeTk:
            def __init__(self, scaling):
                self.scaling = scaling

            def call(self, *args):
                self.asserted_args = args
                return self.scaling

        widget = SimpleNamespace(tk=FakeTk(2.0))

        self.assertEqual(ui_theme.tree_row_height(widget), 63)
        self.assertEqual(widget.tk.asserted_args, ("tk", "scaling"))


class ThemeApplyTests(unittest.TestCase):
    """_apply_theme должен работать на реальном ttk.Treeview для обеих тем.

    Регрессия v5.5.0: токен «accent» отсутствовал в whitelist ttk_colors,
    и BettingAdvisorApp() падал с KeyError на tag_configure("model").
    """

    # Widgets _apply_theme reconfigures; Mock() absorbs .configure() so the
    # test focuses on real ttk.Style/Treeview behavior.
    _MOCK_WIDGETS = (
        "accuracy_back_button", "accuracy_status", "accuracy_table_frame",
        "accuracy_title_label", "all_matches_button", "auto_refresh_switch",
        "btn_refresh", "configure", "empty_state_label",
        "favorites_button", "journal_back_button", "journal_period_selector",
        "journal_sport_selector", "journal_status", "journal_status_selector",
        "journal_table_frame", "journal_title_label", "journal_tree",
        "main_panel", "market_selector", "performance_chart",
        "performance_chart_card", "performance_status",
        "performance_title_label",
        "min_odds_entry", "only_bets_checkbox", "only_top_one_checkbox",
        "save_settings_button", "search_entry",
        "search_reset_button", "settings_back_button", "settings_button",
        "settings_deposit_entry", "settings_status", "sidebar",
        "sidebar_collapse_button", "sidebar_footer", "sidebar_rail",
        "sidebar_scroll", "sidebar_theme_switch", "source_health_label",
        "status_label", "strategy_description", "strategy_selector",
        "theme_selector", "toolbar", "tree_frame",
    )

    @unittest.skipIf(
        sys.platform == "darwin" and os.environ.get("CI") == "true",
        "Headless macOS runner has no WindowServer",
    )
    @unittest.skipUnless(TK_AVAILABLE, "Tk display is not available")
    def test_apply_theme_configures_real_treeview_for_both_themes(self):
        app = object.__new__(gui.BettingAdvisorApp)
        for name in self._MOCK_WIDGETS:
            setattr(app, name, Mock())
        app.open_event_card_widgets = {}
        app.kpi_cards = []
        app.accuracy_summary_cards = []
        app.performance_metric_cards = []
        app.settings_card_frames = []
        app._sidebar_sections = {}
        # tkinter.Widget.__getattr__ would recurse forever on a plain
        # object, so optional widget registries must exist explicitly.
        app.league_checkboxes = {}
        app.rail_buttons = {}
        app.current_page = "matches"
        app.show_favorites = False
        app._render_sidebar = Mock()
        app._render_source_health = Mock()

        root = ui_theme.ctk.CTk()
        root.withdraw()
        # ttk.Style(self) and tree_row_height(self) need a real Tk
        # interpreter; the fake app borrows the withdrawn root's one.
        app.tk = root.tk
        try:
            app.tree = ttk.Treeview(root, style="Sports.Treeview")
            for theme in ("dark", "light"):
                with self.subTest(theme=theme):
                    app._apply_theme(theme)
                    self.assertEqual(app.active_theme, theme)
                    # The model tag is rendered with the accent color.
                    expected_tokens = {
                        "positive": "positive",
                        "negative": "negative",
                        "unpriced": "unpriced",
                        "model": "accent",
                    }
                    for tag, token in expected_tokens.items():
                        options = app.tree.tag_configure(tag)
                        self.assertTrue(
                            options, f"tag {tag!r} was not configured"
                        )
                        self.assertEqual(
                            options.get("foreground"),
                            gui._theme_color(token, theme),
                        )
                    self.assertEqual(
                        gui._theme_color("accent", theme),
                        gui.THEME_COLORS["accent"][
                            0 if theme == "light" else 1
                        ],
                    )
        finally:
            root.destroy()
            ui_theme.ctk.set_appearance_mode("Light")


class TreeColumnLayoutTests(unittest.TestCase):
    def test_remaining_width_is_split_55_45_after_fixed_columns(self):
        widget_width = 1302
        widths = gui.calculate_tree_column_widths(widget_width)
        remaining = (
            widget_width
            - sum(gui.FIXED_TREE_COLUMN_WIDTHS.values())
            - 2
        )

        self.assertEqual(
            {
                column: widths[column]
                for column in gui.FIXED_TREE_COLUMN_WIDTHS
            },
            gui.FIXED_TREE_COLUMN_WIDTHS,
        )
        self.assertEqual(widths["match"] + widths["outcome"], remaining)
        self.assertAlmostEqual(widths["match"] / remaining, 0.55, delta=0.002)

    def test_resize_handler_applies_dynamic_widths_to_tree_columns(self):
        class FakeTree:
            def __init__(self):
                self.widths = {}

            def column(self, column, **options):
                self.widths[column] = options

        tree = FakeTree()
        state = SimpleNamespace(
            tree=tree,
            _pending_resize="old-resize",
            _pending_resize_width=None,
            after=Mock(return_value="scheduled-resize"),
            after_cancel=Mock(),
        )
        event = SimpleNamespace(width=1302)

        gui.BettingAdvisorApp._resize_tree_columns(state, event)
        state.after_cancel.assert_called_once_with("old-resize")
        state.after.assert_called_once_with(
            40, unittest.mock.ANY
        )
        self.assertEqual(state._pending_resize, "scheduled-resize")
        state._pending_resize_width = event.width
        gui.BettingAdvisorApp._apply_tree_column_widths(state)

        expected = gui.calculate_tree_column_widths(event.width)
        self.assertEqual(
            {
                column: options["width"]
                for column, options in tree.widths.items()
            },
            expected,
        )
        self.assertTrue(all(
            options["stretch"] is False
            for options in tree.widths.values()
        ))


class BettingLineFilterTests(unittest.TestCase):
    @staticmethod
    def _row(
        event_id, market_type, probability, verdict="Пропустить",
        odds=1.90, sport="football", ev=None, match_date=None,
        home_team="Chelsea", away_team="Liverpool",
    ):
        return filters.DisplayRow(
            match_label=f"Match {event_id}",
            bookmaker="Book",
            updated_label="—",
            outcome=market_type,
            odds_label="—",
            probability_label="—",
            market_probability_label="—",
            ev_label="—",
            verdict=verdict,
            tag=filters.verdict_status_tag(verdict, odds),
            sport=sport,
            league_name="Англия. Премьер-лига",
            event_id=event_id,
            event_key=(sport, event_id),
            market_index=0,
            market_type=market_type,
            probability=probability,
            odds=odds,
            ev=ev,
            match_date=match_date,
            selection="home",
            market_line=0,
            home_team=home_team,
            away_team=away_team,
        )

    def test_favorite_match_key_normalizes_date_and_team_aliases(self):
        first = filters.favorite_match_key(
            "football",
            datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
            "Man Utd",
            "Liverpool",
        )
        second = filters.favorite_match_key(
            "football",
            "2026-12-05T12:00:00Z",
            "Manchester United",
            "Liverpool",
        )

        self.assertEqual(first, second)

    def test_display_row_caches_favorite_identity_at_construction(self):
        row = self._row(
            "one",
            "moneyline",
            0.6,
            match_date=datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
        )
        cached_key = row.favorite_key
        row.home_team = "Changed team"

        self.assertEqual(
            cached_key,
            filters.favorite_match_key(
                "football",
                datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
                "Chelsea",
                "Liverpool",
            ),
        )
        self.assertEqual(row.favorite_key, cached_key)

    def test_league_filter_takes_precedence_over_sport_filter(self):
        nhl_row = self._row("nhl", "moneyline", 0.6, sport="hockey")
        nhl_row.league_name = "NHL"
        other_hockey_row = self._row("khl", "moneyline", 0.7, sport="hockey")
        other_hockey_row.league_name = "КХЛ"
        football_row = self._row("epl", "moneyline", 0.8, sport="football")
        rows = [nhl_row, other_hockey_row, football_row]

        # A selected league must not be widened back to the whole sport.
        self.assertEqual(
            [
                row.event_id
                for row in filters.filter_display_rows(
                    rows, selected_league="NHL", selected_sport="hockey"
                )
            ],
            ["nhl"],
        )
        # Without a league the sport filter still applies on its own
        # (rows are ordered by model probability).
        self.assertEqual(
            [
                row.event_id
                for row in filters.filter_display_rows(
                    rows, selected_sport="hockey"
                )
            ],
            ["khl", "nhl"],
        )

    def test_favorite_filter_matches_only_saved_match_identities(self):
        match_date = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
        rows = [
            self._row(
                "one", "moneyline", 0.6, match_date=match_date,
                home_team="Chelsea", away_team="Liverpool",
            ),
            self._row(
                "two", "moneyline", 0.7, match_date=match_date,
                home_team="Arsenal", away_team="Tottenham",
            ),
        ]
        favorite = filters.favorite_match_key(
            "football", match_date, "Chelsea", "Liverpool"
        )

        result = filters.filter_display_rows(
            rows, favorite_keys={favorite}
        )

        self.assertEqual([row.event_id for row in result], ["one"])

    def test_empty_favorites_filter_shows_no_rows(self):
        rows = [self._row("one", "moneyline", 0.6)]

        result = filters.filter_display_rows(rows, favorite_keys=set())

        self.assertEqual(result, [])

    def test_top_one_picks_max_ev_row(self):
        # The per-match top pick follows the highest EV, not the highest
        # model probability.
        rows = [
            self._row("one", "moneyline", 0.81, odds=1.35, ev=0.02),
            self._row("one", "total", 0.73, odds=1.95, ev=0.11),
            self._row("two", "moneyline", 0.60, odds=2.40, ev=0.05),
            self._row("two", "total", 0.55, odds=2.10, ev=0.31),
        ]
        filtered = gui.filter_display_rows(rows, only_top_one=True)
        # Top pick per match is max EV; the table itself is then sorted
        # by model probability (default sort mode).
        self.assertEqual(
            [(row.event_id, row.market_type) for row in filtered],
            [("one", "total"), ("two", "total")],
        )

    def test_top_one_without_ev_falls_back_to_probability(self):
        # Rows without a computed EV keep the old probability-based pick.
        rows = [
            self._row("one", "moneyline", 0.62),
            self._row("one", "total", 0.71),
        ]
        filtered = gui.filter_display_rows(rows, only_top_one=True)
        self.assertEqual(filtered[0].market_type, "total")

    def test_market_filter_top_one_and_probability_order(self):
        rows = [
            self._row("one", "moneyline", 0.62),
            self._row("one", "total", 0.71),
            self._row("two", "team_total", 0.81),
            self._row("two", "total", 0.68),
        ]

        filtered = gui.filter_display_rows(
            rows,
            market_filter="Общие тоталы",
            only_top_one=True,
        )

        self.assertEqual([row.event_id for row in filtered], ["one", "two"])
        self.assertEqual(
            [row.probability for row in filtered],
            [0.71, 0.68],
        )

    def test_top_one_requires_real_odds_of_at_least_1_30(self):
        rows = [
            self._row("one", "moneyline", 0.98, odds=None),
            self._row("one", "total", 0.65, odds=1.29),
            self._row("one", "spread", 0.61, odds=1.30),
            self._row("two", "moneyline", 0.57, odds=2.1),
            self._row("three", "moneyline", 0.42, odds=None, sport="ufc"),
            self._row("three", "total", 0.73, odds=None, sport="ufc"),
            self._row("four", "moneyline", 0.75, odds=1.29),
        ]

        filtered = gui.filter_display_rows(rows, only_top_one=True)

        self.assertEqual(
            [(row.event_id, row.market_type) for row in filtered],
            [
                ("three", "total"),
                ("one", "spread"),
                ("two", "moneyline"),
            ],
        )

    def test_top_one_uses_configured_minimum_odds(self):
        rows = [
            self._row("one", "moneyline", 0.81, odds=1.35),
            self._row("one", "total", 0.73, odds=1.55),
        ]
        filtered = gui.filter_display_rows(
            rows, only_top_one=True, min_odds=1.50
        )
        self.assertEqual(
            [(row.market_type, row.odds) for row in filtered],
            [("total", 1.55)],
        )

    def test_match_date_sort_supports_both_directions_and_missing_dates_last(self):
        rows = [
            self._row(
                "later", "moneyline", 0.6,
                match_date=datetime(2026, 12, 6),
            ),
            self._row(
                "earlier", "moneyline", 0.8,
                match_date=datetime(2026, 12, 5),
            ),
            self._row("unknown", "moneyline", 0.9, match_date="—"),
        ]

        ascending = gui.filter_display_rows(
            rows, sort_mode="match_date", sort_descending=False
        )
        descending = gui.filter_display_rows(
            rows, sort_mode="match_date", sort_descending=True
        )

        self.assertEqual(
            [row.event_id for row in ascending],
            ["earlier", "later", "unknown"],
        )
        self.assertEqual(
            [row.event_id for row in descending],
            ["later", "earlier", "unknown"],
        )

    def test_numeric_sort_keeps_dash_and_missing_values_last(self):
        rows = [
            self._row("low", "moneyline", 0.6, odds=1.5, ev="-2.0%"),
            self._row("high", "moneyline", 0.8, odds=2.5, ev="5.0%"),
            self._row("missing", "moneyline", "—", odds="—", ev=None),
        ]

        for column, low_order, high_order in (
            ("odds", ["low", "high", "missing"], ["high", "low", "missing"]),
            ("ev", ["low", "high", "missing"], ["high", "low", "missing"]),
            (
                "model_prob",
                ["low", "high", "missing"],
                ["high", "low", "missing"],
            ),
        ):
            with self.subTest(column=column):
                ascending = gui.filter_display_rows(
                    rows, sort_mode=column, sort_descending=False
                )
                descending = gui.filter_display_rows(
                    rows, sort_mode=column, sort_descending=True
                )
                self.assertEqual(
                    [row.event_id for row in ascending], low_order
                )
                self.assertEqual(
                    [row.event_id for row in descending], high_order
                )

    def test_match_header_cycles_ascending_descending_and_default(self):
        state = SimpleNamespace(
            sort_mode="model_prob",
            sort_descending=True,
            _update_sort_headers=Mock(),
            _render_rows=Mock(),
        )

        gui.BettingAdvisorApp._cycle_match_sort(state)
        self.assertEqual((state.sort_mode, state.sort_descending), ("match_date", False))
        gui.BettingAdvisorApp._cycle_match_sort(state)
        self.assertEqual((state.sort_mode, state.sort_descending), ("match_date", True))
        gui.BettingAdvisorApp._cycle_match_sort(state)
        self.assertEqual((state.sort_mode, state.sort_descending), ("model_prob", True))

    def test_numeric_header_clicks_toggle_and_switch_sort_columns(self):
        state = SimpleNamespace(
            sort_mode="model_prob",
            sort_descending=True,
            _update_sort_headers=Mock(),
            _render_rows=Mock(),
        )

        gui.BettingAdvisorApp._toggle_sort(state, "model_prob")
        self.assertEqual((state.sort_mode, state.sort_descending), ("model_prob", False))
        gui.BettingAdvisorApp._toggle_sort(state, "odds")
        self.assertEqual((state.sort_mode, state.sort_descending), ("odds", True))
        gui.BettingAdvisorApp._toggle_sort(state, "odds")
        self.assertEqual((state.sort_mode, state.sort_descending), ("odds", False))
        gui.BettingAdvisorApp._toggle_sort(state, "ev")
        self.assertEqual((state.sort_mode, state.sort_descending), ("ev", True))

    def test_sort_header_arrows_reflect_active_column_and_direction(self):
        class FakeTree:
            def __init__(self):
                self.headings = {}

            def heading(self, column, **options):
                self.headings[column] = options

        state = SimpleNamespace(
            tree=FakeTree(),
            sort_mode="match_date",
            sort_descending=False,
            _cycle_match_sort=Mock(),
            _toggle_sort=Mock(),
        )

        gui.BettingAdvisorApp._update_sort_headers(state)
        self.assertEqual(
            state.tree.headings["match"]["text"], "Матч ▲"
        )
        self.assertEqual(
            state.tree.headings["model_prob"]["text"],
            "Модель, %",
        )
        state.sort_mode = "odds"
        state.sort_descending = True
        gui.BettingAdvisorApp._update_sort_headers(state)
        self.assertEqual(state.tree.headings["odds"]["text"], "Коэфф. ▼")


class ModelLineTests(unittest.TestCase):
    """Модельная линия (fair odds) вместо «ЛИНИЯ НЕДОСТУПНА» для UFC."""

    def test_model_fair_odds_rounds_inverse_probability(self):
        self.assertEqual(predictor.model_fair_odds(0.5), 2.0)
        self.assertEqual(predictor.model_fair_odds(0.571), 1.75)
        self.assertEqual(predictor.model_fair_odds(1 / 3), 3.0)

    def test_model_fair_odds_rejects_invalid_probabilities(self):
        for bad in (None, 0, 1, -0.2, 1.5, True, float("nan"), "0.5"):
            self.assertIsNone(predictor.model_fair_odds(bad))

    def test_verdict_status_tag_marks_model_line(self):
        self.assertEqual(
            filters.verdict_status_tag(predictor.MODEL_LINE_VERDICT, 1.75),
            "model",
        )
        # Модельная строка остаётся модельной, даже если odds потерялись.
        self.assertEqual(
            filters.verdict_status_tag(predictor.MODEL_LINE_VERDICT, None),
            "model",
        )
        # Прежний вердикт недоступности по-прежнему unpriced.
        self.assertEqual(
            filters.verdict_status_tag("⚠️ ЛИНИЯ НЕДОСТУПНА", None),
            "unpriced",
        )

    def _match(self):
        return {
            "sport": "ufc",
            "external_event_id": "401930356",
            "league_name": "UFC",
            "match_date": datetime(
                2026, 12, 13, 2, tzinfo=timezone.utc
            ),
            "home_team": "Quentin Pasley",
            "away_team": "Junior Tafa",
            "home_record": "4-0-0",
            "away_record": "7-6-0",
        }

    def test_match_views_without_quotes_show_model_line(self):
        app = object.__new__(gui.BettingAdvisorApp)
        with patch.object(
            predictor, "_ufc_statistics_probability", return_value=0.571
        ):
            display_rows, event_cards, signals, analysis = (
                app._build_match_views(
                    [self._match()], {}, "balanced"
                )
            )

        self.assertTrue(display_rows)
        self.assertFalse(signals)
        for row in display_rows:
            self.assertEqual(
                row.bookmaker, predictor.MODEL_LINE_BOOKMAKER
            )
            self.assertEqual(row.verdict, predictor.MODEL_LINE_VERDICT)
            self.assertEqual(row.tag, "model")
            self.assertIsNone(row.ev)
            self.assertAlmostEqual(
                row.odds, predictor.model_fair_odds(row.probability)
            )
        for card in event_cards.values():
            for market in card["markets"]:
                self.assertTrue(market.get("is_model_line"))

    def test_event_card_advice_explains_model_line(self):
        view = object.__new__(event_card.EventCardView)
        view.app = SimpleNamespace(
            settings={"strategy_mode": "balanced"},
            theme_colors={
                key: ("#000000", "#FFFFFF")
                for key in (
                    "positive", "positive_badge", "negative",
                    "negative_badge", "unpriced", "unpriced_badge",
                    "warning", "hero", "hero_border", "hero_text", "table",
                    "border", "card", "text", "muted", "accent",
                )
            },
        )
        view.advice_status = Mock()
        view.advice_outcome = Mock()
        view.advice_win_condition = Mock()
        view.advice_prob_model = Mock()
        view.advice_prob_market = Mock()
        view.advice_edge = Mock()
        view.advice_ev = Mock()
        view.advice_ev_explanation = Mock()
        view.advice_stake = Mock()
        view.advice_kelly = Mock()
        view.advice_note = Mock()
        view.advice_frame = Mock()
        view.advice_title = Mock()
        view.advice_factors_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view.advice_reliability_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view.advice_confident_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view.advice_doubts_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view.advice_stake_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view._draw_probability_bar = Mock()
        view.initial_card = {
            "sport": "ufc",
            "home_team": "Quentin Pasley",
            "away_team": "Junior Tafa",
        }

        market = {
            "market_type": "moneyline",
            "market_line": 0,
            "selection": "home",
            "outcome": "Победа: Quentin Pasley (П1)",
            "model_prob": 0.571,
            "odds": 1.75,
            "ev": None,
            "verdict": predictor.MODEL_LINE_VERDICT,
            "bookmaker": predictor.MODEL_LINE_BOOKMAKER,
            "is_model_line": True,
        }
        view._update_advice(market, 5000)

        note_text = next(
            call[1]["text"]
            for call in view.advice_note.configure.call_args_list
            if "text" in call[1]
        )
        self.assertIn("линия модели", note_text)
        self.assertIn("EV не рассчитывается", note_text)
        self.assertEqual(view._advice_status_tag, "model")
        view.advice_status.configure.assert_any_call(text="ОЖИДАНИЕ")


class SidebarStateTests(unittest.TestCase):
    def test_settings_validate_and_persist_sidebar_state(self):
        validated = predictor.validate_user_settings({
            **predictor.DEFAULT_USER_SETTINGS,
            "sidebar_collapsed": True,
            "collapsed_sports": ["Футбол", "Футбол", " Хоккей "],
        })
        self.assertTrue(validated["sidebar_collapsed"])
        self.assertEqual(validated["collapsed_sports"], ["Футбол", "Хоккей"])

        with self.assertRaises(ValueError):
            predictor.validate_user_settings({
                **predictor.DEFAULT_USER_SETTINGS,
                "sidebar_collapsed": "yes",
            })
        with self.assertRaises(ValueError):
            predictor.validate_user_settings({
                **predictor.DEFAULT_USER_SETTINGS,
                "collapsed_sports": [42],
            })

    def test_collapse_toggle_persists_state(self):
        app = object.__new__(gui.BettingAdvisorApp)
        app.sidebar_collapsed = False
        app.collapsed_sports = set()
        app.settings = dict(predictor.DEFAULT_USER_SETTINGS)
        app.favorites = set()
        app._apply_sidebar_mode = Mock()
        app._render_sidebar = Mock()
        with patch.object(
            gui,
            "save_user_settings",
            side_effect=predictor.validate_user_settings,
        ) as save_settings:
            gui.BettingAdvisorApp._toggle_sidebar_collapse(app)

        self.assertTrue(app.sidebar_collapsed)
        save_settings.assert_called_once()
        saved = save_settings.call_args.args[0]
        self.assertTrue(saved["sidebar_collapsed"])
        app._apply_sidebar_mode.assert_called_once_with()

    def test_section_toggle_persists_collapsed_sports(self):
        app = object.__new__(gui.BettingAdvisorApp)
        app.sidebar_collapsed = False
        app.settings = dict(predictor.DEFAULT_USER_SETTINGS)
        app.favorites = set()
        app.collapsed_sports = set()
        app.section_expanded = {"Футбол": True}
        app._sidebar_sections = {"Футбол": {"content": Mock(), "anim_after": None}}
        app._animate_section = Mock()
        app._render_sidebar = Mock()
        with patch.object(
            gui,
            "save_user_settings",
            side_effect=predictor.validate_user_settings,
        ) as save_settings:
            gui.BettingAdvisorApp._toggle_section(app, "Футбол")
            self.assertEqual(app.collapsed_sports, {"Футбол"})
            saved = save_settings.call_args.args[0]
            self.assertEqual(saved["collapsed_sports"], ["Футбол"])

            gui.BettingAdvisorApp._toggle_section(app, "Футбол")
            self.assertEqual(app.collapsed_sports, set())
            self.assertEqual(
                save_settings.call_args.args[0]["collapsed_sports"], []
            )
        self.assertEqual(app.section_expanded["Футбол"], True)
        app._animate_section.assert_called_with(app._sidebar_sections["Футбол"], True)

    def test_sport_icon_filter_selects_only_that_sport(self):
        def fake_row(sport, league):
            return SimpleNamespace(
                sport=sport,
                league_name=league,
                probability=None,
                match_label="m",
                outcome="o",
            )

        rows = [
            fake_row("football", "PL"),
            fake_row("hockey", "NHL"),
        ]
        football = filters.filter_display_rows(rows, selected_sport="football")
        self.assertEqual(
            [row.sport for row in football], ["football"]
        )
        hockey = filters.filter_display_rows(rows, selected_sport="hockey")
        self.assertEqual([row.sport for row in hockey], ["hockey"])
        everything = filters.filter_display_rows(rows)
        self.assertEqual(len(everything), 2)

    def test_search_filters_rows_by_substring_case_insensitively(self):
        def fake_row(home, away, league):
            return SimpleNamespace(
                sport="football",
                league_name=league,
                home_team=home,
                away_team=away,
                match_label=f"Футбол  ·  {league}  ·  {home} — {away}",
                probability=None,
                outcome="o",
            )

        rows = [
            fake_row("Arsenal", "Chelsea", "Англия. Премьер-лига"),
            fake_row("Real Madrid", "Barcelona", "Испания. Ла Лига"),
            fake_row("Spartak", "Zenit", "Россия. Премьер-лига"),
        ]

        by_team = filters.filter_display_rows(rows, search_query="arsen")
        self.assertEqual(len(by_team), 1)
        self.assertEqual(by_team[0].home_team, "Arsenal")

        by_league = filters.filter_display_rows(rows, search_query="ЛА ЛИГА")
        self.assertEqual(len(by_league), 1)
        self.assertEqual(by_league[0].league_name, "Испания. Ла Лига")

        by_away = filters.filter_display_rows(rows, search_query="chelsea")
        self.assertEqual(len(by_away), 1)
        self.assertEqual(by_away[0].away_team, "Chelsea")

        # Whitespace-only and empty queries keep every row.
        self.assertEqual(len(filters.filter_display_rows(rows, search_query="  ")), 3)
        self.assertEqual(len(filters.filter_display_rows(rows)), 3)

    def test_sport_selection_resets_league_and_favorites(self):
        app = object.__new__(gui.BettingAdvisorApp)
        app.selected_league = "NHL"
        app.selected_sport = None
        app.show_favorites = True
        app._show_matches = Mock()
        app._render_sidebar = Mock()
        app._render_rows = Mock()

        gui.BettingAdvisorApp._select_sport(app, "hockey")

        self.assertEqual(app.selected_sport, "hockey")
        self.assertIsNone(app.selected_league)
        self.assertFalse(app.show_favorites)
        app._render_rows.assert_called_once_with()

    def test_collapsed_rail_painted_from_state(self):
        buttons = {key: Mock() for key in (
            "all", "favorites", "sport:football", "sport:hockey",
            "sport:basketball", "sport:ufc", "sport:tennis",
            "theme", "accuracy", "settings",
        )}
        app = SimpleNamespace(
            sidebar_collapsed=True,
            selected_league=None,
            selected_sport="hockey",
            show_favorites=False,
            current_page="matches",
            theme_colors={
                "selected": "selected",
                "text": "text",
                "hover": "hover",
            },
            rail_buttons=buttons,
        )
        gui.BettingAdvisorApp._render_sidebar_rail(app)
        self.assertEqual(
            buttons["sport:hockey"].configure.call_args.kwargs["fg_color"],
            "selected",
        )
        self.assertEqual(
            buttons["sport:football"].configure.call_args.kwargs["fg_color"],
            "transparent",
        )
        self.assertEqual(
            buttons["settings"].configure.call_args.kwargs["fg_color"],
            "transparent",
        )

    def _sidebar_app(self, collapsed):
        app = object.__new__(gui.BettingAdvisorApp)
        app.sidebar_collapsed = collapsed
        app.sidebar = Mock()
        app.all_matches_button = Mock()
        app.favorites_button = Mock()
        app.sidebar_scroll = Mock()
        app.sidebar_footer = Mock()
        app.settings_button = Mock()
        app.accuracy_button = Mock()
        app.journal_button = Mock()
        app.performance_button = Mock()
        app.brand_title_label = Mock()
        app.brand_subtitle_label = Mock()
        app.sidebar_brand = Mock()
        app.sidebar_collapse_button = Mock()
        app.sidebar_rail = Mock()
        return app

    def test_collapsed_mode_hides_accuracy_button_and_grids_rail(self):
        app = self._sidebar_app(collapsed=True)

        gui.BettingAdvisorApp._apply_sidebar_mode(app)

        # The accuracy button's required width must not keep grid
        # column 0 wider than the 58px strip (it clipped the →| button).
        app.accuracy_button.grid_remove.assert_called_once_with()
        app.sidebar.configure.assert_called_once_with(
            width=gui.SIDEBAR_COLLAPSED_WIDTH
        )
        app.sidebar_rail.grid.assert_called_once_with(
            row=3, column=0, sticky="n", pady=(8, 0)
        )
        app.sidebar_collapse_button.configure.assert_called_once_with(
            text="→|"
        )
        app.sidebar_brand.grid_configure.assert_called_once_with(padx=4)

    def test_expanded_mode_restores_full_sidebar(self):
        app = self._sidebar_app(collapsed=False)

        gui.BettingAdvisorApp._apply_sidebar_mode(app)

        app.sidebar_rail.grid_remove.assert_called_once_with()
        app.sidebar.configure.assert_called_once_with(
            width=gui.SIDEBAR_EXPANDED_WIDTH
        )
        app.accuracy_button.grid.assert_called_once()
        app.sidebar_brand.grid_configure.assert_called_once_with(padx=18)
        app.sidebar_collapse_button.configure.assert_called_once_with(
            text="|←"
        )

    def test_render_sidebar_reasserts_a_drifted_collapsed_layout(self):
        app = self._sidebar_app(collapsed=True)
        app._apply_sidebar_mode = Mock()
        app._render_sidebar_rail = Mock()
        app.sidebar_rail.winfo_ismapped.return_value = False

        gui.BettingAdvisorApp._render_sidebar(app)

        app._apply_sidebar_mode.assert_called_once_with()
        app._render_sidebar_rail.assert_called_once_with()

    def test_render_sidebar_skips_layout_work_when_already_collapsed(self):
        app = self._sidebar_app(collapsed=True)
        app._apply_sidebar_mode = Mock()
        app._render_sidebar_rail = Mock()
        app.sidebar_rail.winfo_ismapped.return_value = True

        gui.BettingAdvisorApp._render_sidebar(app)

        app._apply_sidebar_mode.assert_not_called()
        app._render_sidebar_rail.assert_called_once_with()


class RefreshCooldownTests(unittest.TestCase):
    def _app(self):
        app = object.__new__(gui.BettingAdvisorApp)
        app._closing = False
        app._load_active = False
        app.btn_refresh = Mock()
        app.status_label = Mock()
        app.after = Mock()
        app.settings = {"enabled_leagues": None}
        return app

    def test_load_data_arms_the_cooldown_and_blocks_new_starts(self):
        app = self._app()
        with patch.object(gui.time, "monotonic", return_value=1000.0), \
                patch.object(gui.threading, "Thread") as thread_factory:
            app.load_data()

        thread_factory.return_value.start.assert_called_once()
        self.assertEqual(
            app.__dict__["_refresh_ready_at"],
            1000.0 + gui.REFRESH_COOLDOWN_SECONDS,
        )

        # A second click inside the cooldown must not start a worker.
        with patch.object(gui.time, "monotonic", return_value=1050.0), \
                patch.object(gui.threading, "Thread") as thread_factory:
            app.load_data()

        thread_factory.assert_not_called()

    def test_finished_refresh_keeps_the_button_disabled_with_countdown(self):
        app = self._app()
        with patch.object(gui.time, "monotonic", return_value=1000.5):
            app._refresh_ready_at = 1000.0 + gui.REFRESH_COOLDOWN_SECONDS
            app._apply_refresh_cooldown()

        text = app.btn_refresh.configure.call_args.kwargs["text"]
        expected_countdown = gui.BettingAdvisorApp._format_cooldown(
            gui.REFRESH_COOLDOWN_SECONDS - 0.5
        )
        self.assertIn(expected_countdown, text)
        self.assertEqual(
            app.btn_refresh.configure.call_args.kwargs["state"],
            "disabled",
        )
        app.after.assert_called_once_with(1000, app._tick_refresh_cooldown)

    def test_cooldown_expiry_re_enables_the_refresh_button(self):
        app = self._app()
        app._refresh_ready_at = 1000.0
        with patch.object(gui.time, "monotonic", return_value=2000.0):
            app._apply_refresh_cooldown()

        self.assertEqual(
            app.btn_refresh.configure.call_args.kwargs,
            {"state": "normal", "text": "↻ Обновить"},
        )
        app.after.assert_not_called()

    def test_cooldown_tick_stops_when_the_window_is_closing(self):
        app = self._app()
        app._closing = True

        app._tick_refresh_cooldown()

        app.btn_refresh.configure.assert_not_called()

    def test_safety_net_restores_button_after_expired_cooldown(self):
        app = self._app()
        app._load_active = False
        app._refresh_button_ready = False
        app._refresh_ready_at = 1000.0

        with patch.object(gui.time, "monotonic", return_value=2000.0):
            app._ensure_refresh_button_ready()

        self.assertEqual(
            app.btn_refresh.configure.call_args.kwargs,
            {"state": "normal", "text": "↻ Обновить"},
        )
        self.assertTrue(app._refresh_button_ready)

    def test_safety_net_spares_the_button_while_a_refresh_is_running(self):
        app = self._app()
        app._load_active = True
        app._refresh_button_ready = False
        app._refresh_ready_at = 1000.0

        with patch.object(gui.time, "monotonic", return_value=2000.0):
            app._ensure_refresh_button_ready()

        app.btn_refresh.configure.assert_not_called()

    def test_safety_net_spares_an_already_enabled_button(self):
        app = self._app()
        app._refresh_button_ready = True

        app._ensure_refresh_button_ready()

        app.btn_refresh.configure.assert_not_called()

    def test_cooldown_tick_survives_an_exception_and_restores_button(self):
        app = self._app()
        app._load_active = False
        app._refresh_ready_at = 0.0

        with (
            patch.object(
                app, "_apply_refresh_cooldown",
                side_effect=RuntimeError("boom"),
            ),
            patch.object(gui.time, "monotonic", return_value=2000.0),
        ):
            app._tick_refresh_cooldown()

        self.assertEqual(
            app.btn_refresh.configure.call_args.kwargs,
            {"state": "normal", "text": "↻ Обновить"},
        )


class SourceHealthDisplayTests(unittest.TestCase):
    def setUp(self):
        source_health.reset()

    def tearDown(self):
        source_health.reset()

    def _app(self):
        app = SimpleNamespace()
        app.source_health_label = Mock()
        app.empty_state_label = Mock()
        app.selected_sport = None
        app.selected_league = None
        app.matches = []
        return app

    def test_health_line_lists_every_source_with_its_last_moment(self):
        source_health.record(
            source_health.ESPN, True, datetime(2026, 12, 5, 14, 2)
        )
        source_health.record(
            source_health.DATABASE, False, datetime(2026, 12, 5, 13, 40)
        )
        app = self._app()

        gui.BettingAdvisorApp._render_source_health(app)

        text = app.source_health_label.configure.call_args.kwargs["text"]
        self.assertIn("ESPN: ок", text)
        self.assertIn("БД: ошибка", text)

    def test_health_line_is_skipped_without_a_label(self):
        app = SimpleNamespace()

        gui.BettingAdvisorApp._render_source_health(app)

    def test_espn_failure_hints_at_saved_data(self):
        source_health.record(
            source_health.ESPN, False, datetime(2026, 12, 5, 13, 40)
        )
        app = self._app()

        hint = gui.BettingAdvisorApp._empty_state_hint(app, [])

        self.assertIn("ESPN недоступен", hint)
        self.assertIn("сохранённые данные", hint)

    def test_rows_present_means_no_hint(self):
        app = self._app()

        self.assertIsNone(gui.BettingAdvisorApp._empty_state_hint(app, [1]))

    def test_default_hint_for_a_plain_empty_table(self):
        app = self._app()

        hint = gui.BettingAdvisorApp._empty_state_hint(app, [])

        self.assertIn("Нет матчей", hint)


import calibration
import model_evaluator
import backtesting


class MigrationV8Tests(unittest.TestCase):
    """Миграция v8: раздельные вероятности и закрывающая линия."""

    def test_fresh_schema_has_v8_columns_and_current_version(self):
        with _temp_database():
            conn = sqlite3.connect(os.environ["BETTING_ADVISOR_DB"])
            try:
                columns = {
                    row[1] for row in conn.execute(
                        "PRAGMA table_info(predictions_history)"
                    )
                }
                version = conn.execute(
                    "SELECT MAX(version) FROM schema_version"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertIn("raw_model_prob", columns)
            self.assertIn("market_prob", columns)
            self.assertIn("closing_odds", columns)
            self.assertIn("model_version", columns)
            self.assertEqual(version, 13)

    def test_v7_database_migrates_without_losing_rows(self):
        with TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "legacy.db")
            os.environ["BETTING_ADVISOR_DB"] = db_path
            try:
                conn = sqlite3.connect(db_path)
                try:
                    conn.execute("""
                        CREATE TABLE predictions_history (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            sport TEXT NOT NULL,
                            league_name TEXT NOT NULL DEFAULT 'Unknown',
                            external_event_id TEXT,
                            match_date TIMESTAMP NOT NULL,
                            home_team TEXT NOT NULL,
                            away_team TEXT NOT NULL,
                            market_type TEXT NOT NULL,
                            market_line REAL NOT NULL DEFAULT 0,
                            selection TEXT NOT NULL,
                            outcome TEXT NOT NULL,
                            bookmaker TEXT NOT NULL,
                            odds REAL NOT NULL,
                            model_prob REAL NOT NULL,
                            ev REAL NOT NULL,
                            status TEXT NOT NULL DEFAULT 'pending',
                            actual_home_score INTEGER,
                            actual_away_score INTEGER,
                            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                            settled_at TIMESTAMP
                        )
                    """)
                    conn.execute(
                        "INSERT INTO predictions_history "
                        "(sport, match_date, home_team, away_team, "
                        " market_type, selection, outcome, bookmaker, "
                        " odds, model_prob, ev, status) "
                        "VALUES ('football', '2026-01-10', 'A', 'B', "
                        " 'moneyline', 'home', 'won', 'ESPN', 2.0, 0.6, 0.2, "
                        " 'won')"
                    )
                    conn.execute(
                        "CREATE TABLE schema_version (version INTEGER "
                        " PRIMARY KEY, applied_at TIMESTAMP NOT NULL DEFAULT "
                        " CURRENT_TIMESTAMP)"
                    )
                    conn.execute(
                        "INSERT INTO schema_version (version) VALUES (7)"
                    )
                    conn.commit()
                finally:
                    conn.close()
                database.close_connection_pool()
                self.assertTrue(database.init_db())
                conn = sqlite3.connect(db_path)
                try:
                    columns = {
                        row[1] for row in conn.execute(
                            "PRAGMA table_info(predictions_history)"
                        )
                    }
                    kept = conn.execute(
                        "SELECT odds, model_prob, status "
                        "FROM predictions_history"
                    ).fetchall()
                    version = conn.execute(
                        "SELECT MAX(version) FROM schema_version"
                    ).fetchone()[0]
                finally:
                    conn.close()
                self.assertLessEqual(
                    {"raw_model_prob", "market_prob", "closing_odds",
                     "model_version"},
                    columns,
                )
                self.assertEqual(kept, [(2.0, 0.6, "won")])
                self.assertEqual(version, 13)
            finally:
                os.environ.pop("BETTING_ADVISOR_DB", None)
                database.close_connection_pool()

    def test_save_prediction_signals_stores_split_probabilities(self):
        with _temp_database():
            saved = database.save_prediction_signals([{
                "sport": "football",
                "league_name": "EPL",
                "external_event_id": "ev1",
                "match_date": datetime(2026, 2, 1, tzinfo=timezone.utc),
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "market_type": "total",
                "market_line": 2.5,
                "selection": "over",
                "outcome": "Общий тотал: больше 2.5 (ТБ 2.5)",
                "bookmaker": "ESPN",
                "odds": 1.9,
                "model_prob": 0.57,
                "raw_model_prob": 0.55,
                "market_prob": 0.58,
                "model_version": "market-aware-ensemble-6.2.0",
                "ev": 0.083,
                "verdict": "✅ СТАВИТЬ",
            }])
            self.assertEqual(saved, 1)
            conn = sqlite3.connect(os.environ["BETTING_ADVISOR_DB"])
            try:
                row = conn.execute(
                    "SELECT raw_model_prob, market_prob, model_version, "
                    "closing_odds FROM predictions_history"
                ).fetchone()
            finally:
                conn.close()
            self.assertEqual(
                row,
                (0.55, 0.58, "market-aware-ensemble-6.2.0", None),
            )

    def test_update_closing_odds_updates_only_pending_future_predictions(
        self,
    ):
        with _temp_database():
            base_signal = {
                "sport": "football",
                "league_name": "EPL",
                "external_event_id": "ev1",
                "match_date": datetime.now(timezone.utc) + timedelta(days=2),
                "home_team": "Arsenal",
                "away_team": "Chelsea",
                "market_type": "total",
                "market_line": 2.5,
                "selection": "over",
                "outcome": "Общий тотал: больше 2.5 (ТБ 2.5)",
                "bookmaker": "ESPN",
                "odds": 1.9,
                "model_prob": 0.57,
                "raw_model_prob": 0.55,
                "market_prob": 0.58,
                "model_version": "market-aware-ensemble-6.2.0",
                "ev": 0.083,
                "verdict": "✅ СТАВИТЬ",
            }
            database.save_prediction_signals([base_signal])
            updated = database.update_closing_odds([{
                **base_signal,
                "odds": 2.1,
            }])
            self.assertEqual(updated, 1)
            conn = sqlite3.connect(os.environ["BETTING_ADVISOR_DB"])
            try:
                row = conn.execute(
                    "SELECT odds, closing_odds, model_prob, raw_model_prob, "
                    "market_prob FROM predictions_history"
                ).fetchone()
            finally:
                conn.close()
            # Исходные odds и вероятности не тронуты, closing_odds обновлён.
            self.assertEqual(row, (1.9, 2.1, 0.57, 0.55, 0.58))
            # Начавшийся матч (другое событие) не получает закрывающую линию.
            past_signal = {
                **base_signal,
                "external_event_id": "ev2",
                "match_date": datetime.now(timezone.utc) - timedelta(hours=1),
            }
            database.save_prediction_signals([past_signal])
            updated = database.update_closing_odds([
                {**past_signal, "odds": 2.3}
            ])
            self.assertEqual(updated, 0)


class CalibrationTests(unittest.TestCase):
    """Logistic Stacking (чистый stdlib) и динамические fallback-веса."""

    def test_logit_and_sigmoid_roundtrip(self):
        self.assertAlmostEqual(
            calibration.sigmoid(calibration.logit(0.3)), 0.3, places=12
        )
        self.assertAlmostEqual(calibration.sigmoid(0.0), 0.5, places=12)
        # Клиппирование вырожденных значений не даёт бесконечностей.
        self.assertTrue(math.isfinite(calibration.logit(0.0)))
        self.assertTrue(math.isfinite(calibration.logit(1.0)))

    def test_training_recovers_market_signal_with_l2(self):
        # Истинный процесс: исход определяется только рынком;
        # стекинг должен выучить b1 ≈ 0 и выраженный b2.
        samples = []
        for index in range(400):
            market = 0.2 if index % 2 else 0.8
            outcome = 1 if (index % 8 == 1) else 0
            samples.append((0.5, market, outcome))
        weights = calibration.train_logistic_stacker(samples)
        self.assertIsNotNone(weights)
        intercept, b1, b2 = weights
        # Модель — константа 0.5 (её logit = 0), вес остаётся около
        # инициализации; рынок получает выраженный вес.
        self.assertLess(abs(b1), 0.6)
        self.assertGreater(abs(b2), 0.5)

    def test_training_rejects_invalid_samples(self):
        self.assertIsNone(calibration.train_logistic_stacker([]))
        self.assertIsNone(
            calibration.train_logistic_stacker([(1.5, 0.5, 1)])
        )
        self.assertIsNone(
            calibration.train_logistic_stacker([(0.5, 0.5, 2)])
        )

    def test_cold_start_uses_fixed_market_heavy_fallback(self):
        probability, source = calibration.ensemble_probability(
            0.6, 0.8, [(0.5, 0.5, 1)] * 10
        )
        self.assertEqual(source, "fallback")
        self.assertAlmostEqual(
            probability,
            calibration.FALLBACK_MODEL_WEIGHT * 0.6
            + calibration.FALLBACK_MARKET_WEIGHT * 0.8,
        )

    def test_without_market_prob_the_model_probability_is_kept(self):
        probability, source = calibration.ensemble_probability(0.55, None)
        self.assertEqual((probability, source), (0.55, "raw"))

    def test_mature_quality_sample_transitions_to_stacking(self):
        # Рынок идеально предсказывает исход, модель бесполезна: после
        # накопления полного окна зрелости стекинг должен вытеснить
        # fallback-микс и приблизиться к рыночной вероятности.
        samples = []
        for index in range(600):
            market = 0.9 if index % 2 else 0.1
            outcome = 0 if index % 2 else 1
            samples.append((0.5, market, outcome))
        probability, source = calibration.ensemble_probability(
            0.5, 0.9, samples
        )
        self.assertEqual(source, "stacking")
        self.assertLess(probability, 0.2)

    def test_weak_brier_keeps_weight_on_the_market(self):
        # Обе вероятности вырождены (0.5), исходы 50/50: обученный
        # стекинг не даёт выигрыша по Brier против fallback-микса —
        # качество ниже порога, вес остаётся у fallback-микса.
        samples = [
            (0.5, 0.5, 1.0 if index % 2 else 0.0)
            for index in range(300)
        ]
        probability, source = calibration.ensemble_probability(
            0.9, 0.5, samples
        )
        self.assertEqual(source, "fallback")

    def test_ensemble_probability_rejects_invalid_model_probability(self):
        probability, source = calibration.ensemble_probability(None, 0.5)
        self.assertIsNone(probability)
        self.assertEqual(source, "raw")


class BacktestSplitTests(unittest.TestCase):
    """Хронологический сплит 60/20/20 без утечки будущего в прошлое."""

    def _rows(self, count):
        return [
            {
                "id": index,
                "status": "won" if index % 2 else "lost",
                "outcome": 1.0 if index % 2 else 0.0,
                "odds": 2.0,
                "model_prob": 0.5,
                "raw_model_prob": 0.5,
                "market_prob": 0.5,
                "closing_odds": None,
                "model_version": "market-aware-ensemble-6.2.0",
                "market_type": "moneyline",
                "sport": "football",
            }
            for index in range(count)
        ]

    def test_split_is_chronological_and_sums_to_total(self):
        rows = self._rows(100)
        train, validation, test = backtesting.chronological_split(rows)
        self.assertEqual(len(train), 60)
        self.assertEqual(len(validation), 20)
        self.assertEqual(len(test), 20)
        combined = train + validation + test
        # Точный исходный порядок: ничего не перемешано, ничего не потеряно.
        self.assertEqual(combined, rows)
        # Старые id в train, новые в test: будущее не может утечь в прошлое.
        self.assertLess(max(row["id"] for row in train),
                        min(row["id"] for row in test))

    def test_split_handles_small_samples(self):
        for count in (1, 2, 3, 5, 100):
            with self.subTest(count=count):
                train, validation, test = backtesting.chronological_split(
                    self._rows(count)
                )
                self.assertEqual(
                    len(train) + len(validation) + len(test), count
                )
                self.assertTrue(train)
                if count >= 2:
                    self.assertTrue(test)
                if count >= 3:
                    self.assertTrue(validation)
                    # Порядок отрезков: train старше validation старше test.
                    self.assertLess(
                        train[-1]["id"], validation[0]["id"]
                    )
                    self.assertLess(
                        validation[-1]["id"], test[0]["id"]
                    )

    def test_empty_rows_split_to_empty_parts(self):
        self.assertEqual(backtesting.chronological_split([]), ([], [], []))

    def test_run_backtest_compares_three_strategies(self):
        rows = self._rows(100)
        report = backtesting.run_backtest(rows)
        self.assertEqual(report["train_size"], 60)
        self.assertEqual(report["validation_size"], 20)
        self.assertEqual(report["test_size"], 20)
        self.assertEqual(
            set(report["strategies"]),
            {"model", "market", "ensemble"},
        )
        for name, stats in report["strategies"].items():
            self.assertEqual(stats["count"], 20)
            self.assertIn("brier", stats)
            self.assertIn("log_loss", stats)
            self.assertIn("ece", stats)
        # При одинаковых вероятностях 0.5 метрики всех стратегий равны.
        self.assertAlmostEqual(
            report["strategies"]["model"]["brier"], 0.25, places=12
        )
        self.assertAlmostEqual(
            report["strategies"]["ensemble"]["brier"], 0.25, places=12
        )


class ModelEvaluatorTests(unittest.TestCase):
    """Brier/LogLoss/ECE по бинам, ROI и CLV."""

    def test_ece_zero_for_calibrated_bins(self):
        # Нижний бин: четыре прогноза 0.25 с одним исходом 1 (частота
        # 0.25); верхний: четыре прогноза 0.75 с тремя исходами 1
        # (частота 0.75) — калибровка идеальна, ECE = 0.
        probabilities = [0.25, 0.25, 0.25, 0.25, 0.75, 0.75, 0.75, 0.75]
        outcomes = [0, 0, 0, 1, 1, 1, 1, 0]
        ece, bins = model_evaluator.expected_calibration_error(
            probabilities, outcomes, bin_count=2
        )
        self.assertAlmostEqual(ece, 0.0, places=12)
        self.assertEqual(len(bins), 2)
        self.assertAlmostEqual(bins[0]["mean_prob"], 0.25)
        self.assertAlmostEqual(bins[0]["mean_outcome"], 0.25)
        self.assertAlmostEqual(bins[1]["mean_prob"], 0.75)
        self.assertAlmostEqual(bins[1]["mean_outcome"], 0.75)

    def test_ece_positive_for_overconfident_predictions(self):
        # Все прогнозы 0.9, но фактическая частота 0.5 в верхнем бине:
        # ECE = |0.9 - 0.5| = 0.4.
        ece, _ = model_evaluator.expected_calibration_error(
            [0.9, 0.9], [1, 0], bin_count=10
        )
        self.assertAlmostEqual(ece, 0.4, places=12)

    def test_ece_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            model_evaluator.expected_calibration_error([], [])
        with self.assertRaises(ValueError):
            model_evaluator.expected_calibration_error([1.2], [1])

    def test_closing_line_value_known_values(self):
        # Ставка 2.0, закрытие 2.2 → CLV = +10%.
        self.assertAlmostEqual(
            model_evaluator.closing_line_value(2.0, 2.2), 0.1, places=12
        )
        # Ставка 2.0, закрытие 1.8 → CLV = -10%.
        self.assertAlmostEqual(
            model_evaluator.closing_line_value(2.0, 1.8), -0.1, places=12
        )
        self.assertIsNone(model_evaluator.closing_line_value(2.0, None))
        self.assertIsNone(model_evaluator.closing_line_value(None, 2.0))
        self.assertIsNone(model_evaluator.closing_line_value(2.0, 1.0))

    def test_mean_clv_averages_only_rows_with_closing_odds(self):
        rows = [
            {"odds": 2.0, "closing_odds": 2.2},
            {"odds": 2.0, "closing_odds": None},
            {"odds": 2.0, "closing_odds": 1.8},
        ]
        self.assertAlmostEqual(model_evaluator.mean_clv(rows), 0.0, places=12)
        self.assertIsNone(model_evaluator.mean_clv([
            {"odds": 2.0, "closing_odds": None}
        ]))

    def test_flat_stake_roi_counts_value_bets_only(self):
        rows = [
            {"status": "won", "odds": 2.0},   # EV = 0.2 > 0: ставка
            {"status": "lost", "odds": 2.0},  # EV = 0.2 > 0: ставка
            {"status": "won", "odds": 1.2},   # EV = -0.04: не ставка
            {"status": "lost", "odds": 3.0},  # EV = -0.1: не ставка
        ]
        probabilities = [0.6, 0.6, 0.8, 0.3]
        roi, bet_count = model_evaluator.flat_stake_roi(rows, probabilities)
        self.assertEqual(bet_count, 2)
        # Ставки: +1.0 и -1.0 → ROI = 0.
        self.assertAlmostEqual(roi, 0.0, places=12)
        roi_empty, count_empty = model_evaluator.flat_stake_roi(
            [{"status": "won", "odds": 1.1}], [0.5]
        )
        self.assertIsNone(roi_empty)
        self.assertEqual(count_empty, 0)

    def test_evaluate_probability_set_bundles_metrics(self):
        metrics = model_evaluator.evaluate_probability_set(
            [0.8, 0.4], [1, 0]
        )
        self.assertAlmostEqual(metrics["brier"], 0.1, places=12)
        self.assertAlmostEqual(
            metrics["log_loss"], 0.3669845875401002, places=12
        )
        self.assertGreaterEqual(metrics["ece"], 0.0)
        self.assertLessEqual(metrics["ece"], 1.0)


class ExpandedHockeyLeaguesTests(unittest.TestCase):
    """Релиз 5.8.0: новые хоккейные турниры ESPN API.

    Каждый slug подключён только после живой проверки scoreboard
    (HTTP 200 + валидные события со счетами); лиги, отвечающие HTTP 400
    (АХЛ, КХЛ, ШХЛ, Лиига, DEL и федеративные турниры), сознательно
    исключены из сборщиков.
    """

    NEW_LEAGUES = {
        "hockey/mens-college-hockey": "США. NCAA. Мужчины",
        "hockey/womens-college-hockey": "США. NCAA. Женщины",
        "hockey/olympics-mens-ice-hockey": "Олимпиада. Мужчины",
        "hockey/olympics-womens-ice-hockey": "Олимпиада. Женщины",
    }

    # ESPN отвечает на эти слаги HTTP 400: они не должны попасть в
    # ESPN_LEAGUES, чтобы не ломать сбор и не плодить ошибки в логах.
    REJECTED_LEAGUES = (
        "hockey/ahl",
        "hockey/khl",
        "hockey/shl",
        "hockey/liiga",
        "hockey/del",
        "hockey/echl",
        "hockey/champions-hockey-league",
        "hockey/hockey-world-championship",
    )

    @staticmethod
    def _completed_competition(home, away, home_score, away_score):
        return {
            "status": {"type": {"completed": True}},
            "date": "2025-11-15T23:00:00Z",
            "competitors": [
                {
                    "homeAway": "home",
                    "team": {"displayName": home},
                    "score": str(home_score),
                },
                {
                    "homeAway": "away",
                    "team": {"displayName": away},
                    "score": str(away_score),
                },
            ],
        }

    def test_new_leagues_are_registered_with_hockey_sport(self):
        for code, name in self.NEW_LEAGUES.items():
            with self.subTest(league=code):
                entry = espn_client.ESPN_LEAGUES[code]
                self.assertEqual(entry["sport"], "hockey")
                self.assertEqual(entry["league_name"], name)

    def test_leagues_with_http_400_are_not_registered(self):
        for code in self.REJECTED_LEAGUES:
            with self.subTest(league=code):
                self.assertNotIn(code, espn_client.ESPN_LEAGUES)

    def test_new_leagues_are_resolved_by_the_allowlist(self):
        enabled = list(self.NEW_LEAGUES)
        self.assertEqual(
            espn_client.resolve_leagues(None, enabled), enabled
        )

    def test_new_leagues_appear_in_sidebar_navigation(self):
        hockey_section = next(
            leagues
            for sport, _title, leagues in gui.NAVIGATION_SECTIONS
            if sport == "hockey"
        )
        hockey_names = {label for label, _code in hockey_section}
        for name in self.NEW_LEAGUES.values():
            with self.subTest(league=name):
                self.assertIn(name, hockey_names)

    def test_ncaa_season_starts_in_october_olympics_in_january(self):
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        ncaa_start = data_collector._season_start_for_league(
            "hockey/mens-college-hockey", now
        )
        self.assertEqual((ncaa_start.year, ncaa_start.month, ncaa_start.day),
                         (2026, 10, 1))
        olympics_start = data_collector._season_start_for_league(
            "hockey/olympics-mens-ice-hockey", now
        )
        self.assertEqual(
            (olympics_start.year, olympics_start.month, olympics_start.day),
            (2026, 1, 1),
        )

    def test_new_league_results_are_parsed_with_scores_and_winner(self):
        event = {
            "id": "event-1",
            "date": "2025-11-15T23:00:00Z",
            "competitions": [self._completed_competition(
                "Quinnipiac Bobcats", "Boston University Terriers", 6, 2
            )],
        }
        result = data_collector._parse_completed_competition(
            event, event["competitions"][0], "hockey/mens-college-hockey"
        )

        self.assertIsNotNone(result)
        self.assertEqual(result[0], "hockey")
        self.assertEqual(result[2], "Quinnipiac Bobcats")
        self.assertEqual(result[3], "Boston University Terriers")
        self.assertEqual((result[4], result[5]), (6, 2))
        self.assertEqual(result[6], "home")
        self.assertEqual(result[7], "США. NCAA. Мужчины")

    def test_new_league_odds_rows_keep_sport_and_league_name(self):
        rows = odds_collector._build_odds_rows(
            [
                {
                    "id": "event-1",
                    "date": "2026-02-22T13:10:00Z",
                    "competitions": [
                        {
                            "id": "game-1",
                            "competitors": [
                                {
                                    "homeAway": "home",
                                    "team": {"displayName": "Canada"},
                                },
                                {
                                    "homeAway": "away",
                                    "team": {"displayName": "United States"},
                                },
                            ],
                        }
                    ],
                    "odds": [
                        {
                            "provider": {"id": "book-1", "name": "Book"},
                            "moneyline": {
                                "home": {"close": {"odds": "-110"}},
                                "away": {"close": {"odds": "-110"}},
                            },
                        }
                    ],
                }
            ],
            datetime(2026, 2, 20, tzinfo=timezone.utc),
            "hockey/olympics-mens-ice-hockey",
        )

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1], "hockey")
        self.assertEqual(rows[0][-1], "Олимпиада. Мужчины")

    def test_poisson_model_is_league_scoped_for_new_leagues(self):
        stats = [
            {
                "league_home_avg": 3.0, "league_away_avg": 2.8,
                "team_role": None, "venue": None,
            },
            {
                "team_role": "home_team", "venue": "home",
                "goals_for_avg": 3.6, "goals_against_avg": 2.4,
                "match_count": 10,
            },
            {
                "team_role": "away_team", "venue": "away",
                "goals_for_avg": 2.2, "goals_against_avg": 3.1,
                "match_count": 10,
            },
        ]
        with patch.object(
            predictor, "get_team_goal_stats", return_value=stats
        ) as loader:
            matrix = predictor.get_score_probability_matrix(
                "hockey",
                "Quinnipiac Bobcats",
                "Boston University Terriers",
                "США. NCAA. Мужчины",
            )

        self.assertIsNotNone(matrix)
        loader.assert_called_once_with(
            "hockey",
            predictor.normalize_team_name("Quinnipiac Bobcats"),
            predictor.normalize_team_name("Boston University Terriers"),
            "США. NCAA. Мужчины",
        )
        total_probability = sum(sum(row) for row in matrix)
        self.assertAlmostEqual(total_probability, 1.0, places=9)


class MainAdviceModelTests(unittest.TestCase):
    """Главный совет 5.8.0: статусы, линия, Kelly, факторы, надёжность."""

    def _market(self, **overrides):
        market = {
            "market_type": "total",
            "market_line": 5.5,
            "selection": "over",
            "outcome": "Общий тотал: больше 5.5 (ТБ 5.5)",
            "model_prob": 0.58,
            "raw_model_prob": 0.55,
            "market_prob": 0.50,
            "market_margin": 0.048,
            "push_prob": 0.0,
            "odds": 2.10,
            "ev": 0.218,
            "verdict": "✅ СТАВИТЬ",
            "bookmaker": "espn",
            "last_updated_at": datetime.now(timezone.utc),
            "expected_home_score": 3.2,
            "expected_away_score": 2.7,
        }
        market.update(overrides)
        return market

    @staticmethod
    def _reliability(sample_count=120, **overrides):
        reliability = {
            "sample_count": sample_count,
            "brier": 0.19 if sample_count else None,
            "ece": 0.03 if sample_count else None,
            "calibration_status": (
                "активный stacking" if sample_count else None
            ),
            "uncertainty": None,
            "uncertainty_pp": 3.0 if sample_count >= 30 else None,
        }
        reliability.update(overrides)
        return reliability

    def _advice(self, markets, focus_market=None, sample_count=120, **kwargs):
        kwargs.setdefault(
            "reliability_loader",
            lambda _sport, _market_type, _model, _market: self._reliability(
                sample_count
            ),
        )
        kwargs.setdefault("sport", "hockey")
        kwargs.setdefault("home_team", "Boston Bruins")
        kwargs.setdefault("away_team", "Toronto Maple Leafs")
        kwargs.setdefault("strategy_mode", "balanced")
        kwargs.setdefault("deposit", 5000.0)
        # Статус качества рынка задан явно: unit-тесты совета не зависят
        # от состояния analysis_log реальной базы.
        kwargs.setdefault("market_status", "ok")
        return predictor.build_main_advice(
            markets, focus_market=focus_market, **kwargs
        )

    def test_value_status_requires_fresh_line_ev_and_samples(self):
        advice = self._advice([self._market()])

        self.assertEqual(advice["status"], "VALUE")
        self.assertFalse(advice["is_model_line"])
        self.assertFalse(advice["odds_stale"])
        self.assertEqual(advice["odds_source"], "espn")
        self.assertEqual(advice["win_condition"], (
            "В матче будет заброшено 6 или более шайб"
        ))
        self.assertEqual(advice["match_name"],
                         "Бостон Брюинз — Торонто Мейпл Лифс")

    def test_waiting_status_when_line_is_stale(self):
        stale_time = datetime.now(timezone.utc) - timedelta(hours=30)
        advice = self._advice(
            [self._market(last_updated_at=stale_time)]
        )

        self.assertEqual(advice["status"], "ОЖИДАНИЕ")
        self.assertTrue(advice["odds_stale"])
        self.assertIn("устарел", advice["reason"])

    def test_waiting_status_with_only_model_line(self):
        advice = self._advice([self._market(
            odds=None, ev=None, is_model_line=True,
            bookmaker=predictor.MODEL_LINE_BOOKMAKER, market_prob=None,
        )])

        self.assertEqual(advice["status"], "ОЖИДАНИЕ")
        self.assertTrue(advice["is_model_line"])
        self.assertIsNone(advice["odds_source"])
        self.assertIn("линии модели", advice["reason"])

    def test_waiting_status_with_insufficient_samples(self):
        advice = self._advice(
            [self._market()], sample_count=10
        )

        self.assertEqual(advice["status"], "ОЖИДАНИЕ")
        self.assertIn("Мало наблюдений по рынку", advice["reason"])
        self.assertIn("10 из 50", advice["reason"])

    def test_no_bet_status_when_ev_below_strategy_threshold(self):
        advice = self._advice([self._market(ev=0.01)])

        self.assertEqual(advice["status"], "НЕТ СТАВКИ")
        self.assertIn("порога стратегии", advice["reason"])

    def test_no_bet_status_without_markets(self):
        advice = self._advice([])

        self.assertEqual(advice["status"], "НЕТ СТАВКИ")
        self.assertIsNone(advice["outcome"])
        self.assertIsNone(advice["win_condition"])

    def test_no_bet_status_with_invalid_model_probability(self):
        for bad_value in (1.5, -0.2, True, None, "0.6"):
            with self.subTest(model_prob=bad_value):
                advice = self._advice([self._market(model_prob=bad_value)])
                self.assertEqual(advice["status"], "НЕТ СТАВКИ")
                self.assertIsNone(advice["model_prob"])

    def test_edge_pp_is_difference_between_model_and_devig_market(self):
        advice = self._advice([self._market()])

        self.assertAlmostEqual(advice["edge_pp"], 8.0, places=9)

    def test_kelly_stake_steps_use_full_kelly_multiplier_and_cap(self):
        advice = self._advice([self._market()])

        # Полный Kelly = EV / (кэф − 1).
        self.assertAlmostEqual(
            advice["full_kelly_fraction"], 0.218 / 1.10, places=12
        )
        self.assertEqual(advice["kelly_multiplier"], 0.25)
        self.assertEqual(advice["kelly_cap_fraction"], 0.05)
        # 0.25 × 0.218 / 1.10 = 4.95% — ниже cap 5%.
        self.assertAlmostEqual(advice["stake_fraction"], 0.0495454, places=5)
        self.assertAlmostEqual(advice["stake_percent"], 4.9545, places=3)
        self.assertAlmostEqual(advice["stake_amount"], 247.727, places=2)

    def test_stake_is_capped_by_strategy_limit(self):
        advice = self._advice(
            [self._market(odds=1.5, ev=0.5, model_prob=0.9)]
        )

        self.assertEqual(advice["stake_fraction"], 0.05)
        self.assertAlmostEqual(advice["stake_amount"], 250.0, places=9)

    def test_win_condition_texts_cover_sport_markets(self):
        cases = (
            (("moneyline", "home", 0, "hockey", "Boston Bruins"),
             "Победа Бостон Брюинз (П1) в основное время"),
            (("moneyline", "away", 0, "hockey", ""),
             "Победа гостей (П2) в основное время"),
            (("total", "over", 5.5, "hockey", ""),
             "В матче будет заброшено 6 или более шайб"),
            (("total", "under", 5.5, "hockey", ""),
             "В матче будет заброшено не более 5 шайб"),
            (("spread", "home", -1.5, "hockey", "Boston Bruins"),
             "Бостон Брюинз победит с преимуществом в 2 шайбы и больше"),
            (("team_total", "home_over", 1.5, "hockey", "Boston Bruins"),
             "Заброшено Бостон Брюинз: 2 или более шайб"),
            (("both_teams_to_score", "yes", 0, "hockey", ""),
             "Обе команды забросят хотя бы по одной шайбе"),
            (("correct_score", "2:1", 0, "football", ""),
             "Матч завершится со счётом 2:1"),
        )
        for (market_type, selection, line, sport, team), expected in cases:
            with self.subTest(market=(market_type, selection, sport)):
                self.assertEqual(
                    predictor.win_condition_text(
                        market_type, selection, line, sport, team, ""
                    ),
                    expected,
                )

    def test_factors_use_only_real_calculated_numbers(self):
        advice = self._advice([self._market()])
        joined = "\n".join(advice["factors"])

        self.assertIn("Ожидаемый счёт модели: 3.20 — 2.70", joined)
        self.assertIn("Вероятность модели 58.0%", joined)
        self.assertIn("рынка без маржи 50.0%", joined)
        self.assertIn("перевес +8.0 п.п.", joined)
        self.assertIn("Маржа линии букмекера: 4.8%", joined)
        self.assertIn("EV при коэффициенте 2.10: +21.8%", joined)
        self.assertIn("Источник линии: espn", joined)

    def test_factors_stay_honest_without_market_data(self):
        advice = self._advice([self._market(
            odds=None, ev=None, market_prob=None, market_margin=None,
            expected_home_score=None, expected_away_score=None,
            is_model_line=True, bookmaker=predictor.MODEL_LINE_BOOKMAKER,
        )])
        joined = "\n".join(advice["factors"])

        self.assertNotIn("Источник линии", joined)
        self.assertNotIn("Маржа линии", joined)
        self.assertIn("Вероятность модели 58.0%", joined)

    def test_reliability_fields_surface_from_the_loader(self):
        advice = self._advice(
            [self._market()],
            sample_count=200,
        )

        self.assertEqual(advice["sample_count"], 200)
        self.assertAlmostEqual(advice["brier"], 0.19, places=9)
        self.assertAlmostEqual(advice["ece"], 0.03, places=9)
        self.assertEqual(advice["calibration_status"], "активный stacking")
        self.assertAlmostEqual(advice["uncertainty_pp"], 3.0, places=9)

    def test_wilson_uncertainty_needs_a_minimum_sample(self):
        self.assertIsNone(predictor._wilson_uncertainty_pp(0.6, 10))
        self.assertIsNone(predictor._wilson_uncertainty_pp(0.6, 29))
        interval = predictor._wilson_uncertainty_pp(0.6, 30)
        self.assertIsNotNone(interval)
        lower_bound, upper_bound, half_width = interval
        self.assertLess(lower_bound, 0.6)
        self.assertGreater(upper_bound, 0.6)
        self.assertAlmostEqual(
            upper_bound - lower_bound, 2.0 * half_width, places=12
        )
        # Некорректные входные данные честно дают «нет оценки».
        self.assertIsNone(predictor._wilson_uncertainty_pp(1.5, 100))
        self.assertIsNone(predictor._wilson_uncertainty_pp(True, 100))

    def test_default_reliability_loader_survives_database_failure(self):
        with patch.object(
            predictor._ensemble_calibrator,
            "_load_samples",
            side_effect=ConnectionError("no database"),
        ):
            reliability = predictor._default_reliability_loader(
                "hockey", "total", 0.6, 0.5
            )

        self.assertEqual(reliability["sample_count"], 0)
        self.assertIsNone(reliability["brier"])
        self.assertIsNone(reliability["ece"])
        self.assertEqual(reliability["calibration_status"], "холодный старт")
        self.assertIsNone(reliability["uncertainty_pp"])

    def test_ev_explanation_speaks_in_units_of_turnover(self):
        explanation = predictor._ev_explanation(0.042)
        self.assertEqual(explanation, (
            "Ожидаемая прибыль +4.2 ед. на каждые 100 ед. оборота "
            "на дистанции"
        ))
        self.assertIsNone(predictor._ev_explanation(None))
        self.assertIsNone(predictor._ev_explanation(float("nan")))

    def test_deposit_is_included_in_the_stake_block(self):
        advice = self._advice([self._market()], deposit=0.0)
        self.assertEqual(advice["deposit"], 0.0)
        self.assertEqual(advice["stake_amount"], 0.0)
        advice = self._advice([self._market()], deposit=-5)
        self.assertIsNone(advice["deposit"])
        self.assertIsNone(advice["stake_amount"])


class MainAdviceCardTests(unittest.TestCase):
    """Карточка 5.8.0: шкала вероятностей и сворачиваемые разделы."""

    _THEME_COLORS = {
        "positive": "green", "positive_badge": "green-tint",
        "negative": "red", "negative_badge": "red-tint",
        "unpriced": "gray", "unpriced_badge": "gray-tint",
        "accent": "accent", "warning": "amber",
        "hero": "hero", "hero_border": "hero-border",
        "hero_text": "hero-text", "table": "table", "border": "border",
        "card": "card", "text": "text", "muted": "muted",
    }

    def _view(self):
        view = object.__new__(event_card.EventCardView)
        view.app = SimpleNamespace(
            settings={"strategy_mode": "balanced"},
            theme_colors={
                key: (value, value)
                for key, value in self._THEME_COLORS.items()
            },
        )
        view._advice_status_tag = "unpriced"
        view._advice_ev_positive = False
        view._advice_probs = {"model": None, "market": None}
        for name in (
            "advice_status", "advice_outcome", "advice_win_condition",
            "advice_prob_model", "advice_prob_market", "advice_edge",
            "advice_ev", "advice_ev_explanation", "advice_stake",
            "advice_kelly", "advice_note", "advice_frame", "advice_title",
        ):
            setattr(view, name, Mock())
        view.advice_prob_canvas = Mock()
        view.advice_prob_canvas.winfo_width.return_value = 200
        view.advice_factors_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view.advice_reliability_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view.advice_confident_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view.advice_doubts_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        view.advice_stake_section = SimpleNamespace(
            label=Mock(), apply_theme=Mock()
        )
        return view

    def test_advice_sections_show_reliability_and_stake_details(self):
        view = self._view()
        market = {
            "market_type": "total",
            "market_line": 5.5,
            "selection": "over",
            "outcome": "Общий тотал: больше 5.5 (ТБ 5.5)",
            "model_prob": 0.58,
            "raw_model_prob": 0.55,
            "market_prob": 0.50,
            "market_margin": 0.048,
            "push_prob": 0.0,
            "odds": 2.10,
            "ev": 0.218,
            "verdict": "✅ СТАВИТЬ",
            "bookmaker": "espn",
            "last_updated_at": datetime.now(timezone.utc),
            "expected_home_score": 3.2,
            "expected_away_score": 2.7,
        }
        reliability = {
            "sample_count": 120,
            "brier": 0.19,
            "ece": 0.03,
            "calibration_status": "активный stacking",
            "uncertainty": None,
            "uncertainty_pp": 3.0,
        }

        with patch.object(
            predictor, "_default_reliability_loader",
            return_value=reliability,
        ):
            view._update_advice(market, 5000.0)

        factors_text = view.advice_factors_section.label.configure.call_args[
            1
        ]["text"]
        self.assertIn("Ожидаемый счёт модели", factors_text)
        reliability_text = (
            view.advice_reliability_section.label.configure.call_args[1][
                "text"
            ]
        )
        self.assertIn("Завершённых наблюдений по рынку: 120",
                      reliability_text)
        self.assertIn("Brier Score: 0.1900", reliability_text)
        self.assertIn("ECE: 0.0300", reliability_text)
        self.assertIn("Калибровка: активный stacking", reliability_text)
        self.assertIn("±3.0 п.п.", reliability_text)
        stake_text = (
            view.advice_stake_section.label.configure.call_args[1]["text"]
        )
        self.assertIn("Банк (депозит)", stake_text)
        self.assertIn("Полный Kelly: 19.82%", stake_text)
        self.assertIn("Доля Kelly стратегии: 0.25×", stake_text)
        self.assertIn("Верхнее ограничение (cap): 5.00%", stake_text)
        self.assertIn("Итоговая ставка", stake_text)

    def test_waiting_status_uses_warning_badge_and_neutral_card(self):
        view = self._view()
        stale_time = datetime.now(timezone.utc) - timedelta(hours=30)
        market = {
            "market_type": "total",
            "market_line": 5.5,
            "selection": "over",
            "outcome": "Тотал больше 5.5",
            "model_prob": 0.58,
            "market_prob": 0.50,
            "odds": 2.10,
            "ev": 0.218,
            "bookmaker": "espn",
            "last_updated_at": stale_time,
        }

        view._render_advice(predictor.build_main_advice(
            [market], sport="hockey", strategy_mode="balanced",
            deposit=1000.0,
            reliability_loader=lambda *_args: (
                MainAdviceModelTests._reliability(120)
            ),
        ))

        view.advice_status.configure.assert_any_call(text="ОЖИДАНИЕ")
        self.assertEqual(view._advice_status_tag, "waiting")

    def test_probability_bar_draws_model_and_market_bands(self):
        view = self._view()
        rectangles = []

        def record(*args, **kwargs):
            rectangles.append((args, kwargs))
            return len(rectangles)

        canvas = Mock()
        canvas.winfo_width.return_value = 200
        canvas.create_rectangle.side_effect = record
        canvas.create_text.side_effect = record
        view.advice_prob_canvas = canvas

        view._advice_probs = {"model": 0.58, "market": 0.50}
        view._draw_probability_bar()

        fills = [
            kwargs.get("fill") or args[-1]
            for args, kwargs in rectangles
            if (kwargs.get("fill") or (args and args[-1] in
                {"accent", "muted", "gray-tint"}))
        ]
        self.assertIn("accent", fills)
        self.assertIn("muted", fills)

        canvas.delete("all")
        rectangles.clear()
        view._advice_probs = {"model": None, "market": None}
        view._draw_probability_bar()
        texts = [kwargs.get("text") for _args, kwargs in rectangles]
        self.assertTrue(any(
            "Вероятности недоступны" == text for text in texts
        ))


class GuiLoadCompletionTests(unittest.TestCase):
    """Обработчик завершения загрузки: MODEL_VERSION попадает в analysis_log.

    Регрессия NameError 'MODEL_VERSION' в gui._build_match_views: тест
    реально вызывает сборку представлений на временной БД и сохранение
    кандидатов, где записывается версия модели.
    """

    @staticmethod
    def _goal_stats():
        return [
            {"team_role": "home_team", "venue": "home", "match_count": 5,
             "goals_for_avg": 2.0, "goals_against_avg": 1.0,
             "league_home_avg": 1.5, "league_away_avg": 1.2},
            {"team_role": "home_team", "venue": "away", "match_count": 5,
             "goals_for_avg": 1.4, "goals_against_avg": 1.3,
             "league_home_avg": 1.5, "league_away_avg": 1.2},
            {"team_role": "away_team", "venue": "home", "match_count": 5,
             "goals_for_avg": 1.6, "goals_against_avg": 1.1,
             "league_home_avg": 1.5, "league_away_avg": 1.2},
            {"team_role": "away_team", "venue": "away", "match_count": 5,
             "goals_for_avg": 0.9, "goals_against_avg": 1.7,
             "league_home_avg": 1.5, "league_away_avg": 1.2},
        ]

    def test_analysis_candidates_carry_model_version(self):
        with _temp_database():
            now = datetime.now(timezone.utc)
            match_date = now + timedelta(hours=10)
            database.save_current_matches([(
                "g1", "football", "Англия. Премьер-лига", match_date,
                "Arsenal", "Chelsea", "10-2", "8-3", now,
            )])
            database.save_current_odds([
                ("g1", "football", match_date, "Arsenal", "Chelsea",
                 "espn", "ESPN", "moneyline", 0.0, "home", 2.5, now,
                 "Англия. Премьер-лига"),
                ("g1", "football", match_date, "Arsenal", "Chelsea",
                 "espn", "ESPN", "moneyline", 0.0, "draw", 3.2, now,
                 "Англия. Премьер-лига"),
                ("g1", "football", match_date, "Arsenal", "Chelsea",
                 "espn", "ESPN", "moneyline", 0.0, "away", 2.9, now,
                 "Англия. Премьер-лига"),
            ])
            app = object.__new__(gui.BettingAdvisorApp)
            app._cancel_event = None
            app.settings = {"strategy_mode": "balanced"}
            matches = database.get_upcoming_matches(limit=10)
            self.assertEqual(len(matches), 1)

            predictor._score_matrix_cache.clear()
            with patch.object(
                predictor, "get_team_goal_stats",
                return_value=self._goal_stats(),
            ):
                grouped_quotes, _warnings = app._load_grouped_quotes()
                display_rows, event_cards, signals, candidates = (
                    app._build_match_views(
                        matches, grouped_quotes, "balanced",
                    )
                )

            self.assertTrue(display_rows)
            self.assertTrue(event_cards)
            self.assertTrue(candidates)
            # Именно то место, где использовался неимпортированный
            # MODEL_VERSION, — теперь версия модели доходит до записи.
            self.assertEqual(
                {c["model_version"] for c in candidates},
                {predictor.MODEL_VERSION},
            )
            self.assertEqual(
                {c["model_version"] for c in candidates},
                {"market-aware-ensemble-6.2.0"},
            )
            # Запись в БД с версией модели проходит без ошибок.
            self.assertEqual(
                database.save_analysis_candidates(candidates),
                len(candidates),
            )

    def test_gui_imports_model_version_from_predictor(self):
        self.assertEqual(
            gui.MODEL_VERSION, "market-aware-ensemble-6.2.0"
        )
        self.assertIs(gui.MODEL_VERSION, predictor.MODEL_VERSION)


if __name__ == "__main__":
    unittest.main()
