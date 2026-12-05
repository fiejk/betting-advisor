import os
import logging
import logging.handlers
import source_health
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import queue
from threading import Barrier, BrokenBarrierError, Event, Lock
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sqlite3
import unittest
from unittest.mock import Mock, patch

import requests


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


import config
import database
import data_collector
import espn_client
import event_card
import filters
import gui
import chess_client
import ui_theme
import odds_collector
import predictor


class ConfigurationTests(unittest.TestCase):
    def test_database_path_defaults_to_appdata(self):
        with patch.dict(os.environ, {"APPDATA": "Z:/Users/test"}):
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
        import struct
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
        self.assertAlmostEqual(matrix[1][0] / matrix[0][0], expected_home_rate)
        self.assertAlmostEqual(matrix[0][1] / matrix[0][0], expected_away_rate)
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

        expected_probability = (0.6 + market_probability) / 2
        self.assertAlmostEqual(result["market_prob"], market_probability)
        self.assertAlmostEqual(result["raw_model_prob"], 0.6)
        self.assertAlmostEqual(result["model_prob"], expected_probability)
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
        self.assertAlmostEqual(result["model_prob"], 0.425)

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
            "football", "Chelsea", "Liverpool"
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
                "fetch_and_save_chess_upcoming",
                return_value=0,
            ),
            patch.object(
                odds_collector,
                # The supplemental tennis feed opens its own session;
                # this test counts only the ESPN worker sessions.
                "fetch_sofa_tennis_events",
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
        # each of them opens its own thread-local session.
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

    def test_upcoming_tennis_fetch_widens_window_to_thirty_days(self):
        fetch = Mock(return_value=[])
        with (
            patch.object(odds_collector, "_fetch_events", fetch),
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(odds_collector, "save_current_matches"),
            patch.object(odds_collector, "save_current_odds", return_value=0),
            patch.object(odds_collector, "prune_stale_data"),
            patch.object(
                odds_collector,
                "fetch_and_save_chess_upcoming",
                return_value=0,
            ),
        ):
            odds_collector.fetch_and_save_upcoming_odds(
                days_ahead=5, league="tennis/atp"
            )

        fetch.assert_called_once()
        league, start, _session, end = fetch.call_args.args
        self.assertEqual(league, "tennis/atp")
        self.assertEqual(end - start, timedelta(days=30))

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
            patch.object(
                odds_collector,
                "fetch_and_save_chess_upcoming",
                return_value=0,
            ),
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
            patch.object(
                data_collector, "fetch_and_save_chess_history", return_value=0
            ),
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
            patch.object(
                odds_collector,
                "fetch_and_save_chess_upcoming",
                return_value=0,
            ),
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
            patch.object(
                odds_collector,
                "fetch_and_save_chess_upcoming",
                return_value=0,
            ),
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
            patch.object(
                data_collector, "fetch_and_save_chess_history", return_value=0
            ),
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
            patch.object(
                data_collector, "fetch_and_save_chess_history", return_value=0
            ),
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
            patch.object(
                data_collector, "fetch_and_save_chess_history", return_value=0
            ),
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
            patch.object(
                data_collector, "fetch_and_save_chess_history", return_value=0
            ),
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
                odds_collector, "fetch_and_save_chess_upcoming",
                return_value=0,
            ),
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
                odds_collector, "fetch_and_save_chess_upcoming",
                return_value=0,
            ),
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


class ChessClientTests(unittest.TestCase):
    @staticmethod
    def _epoch_ms(moment):
        return int(moment.timestamp() * 1000)

    def setUp(self):
        self.past_ms = self._epoch_ms(
            datetime(2026, 1, 15, 13, tzinfo=timezone.utc)
        )
        self.live_ms = self._epoch_ms(
            datetime(2026, 1, 16, 12, tzinfo=timezone.utc)
        )
        self.future_ms = self._epoch_ms(
            datetime(2027, 1, 20, 12, tzinfo=timezone.utc)
        )
        self.broadcasts = [{
            "tour": {"id": "tour-1", "name": "Tata Steel Chess"},
            "rounds": [
                {"id": "round-final", "name": "Round 2",
                 "startsAt": self.past_ms},
                {"id": "round-live", "name": "Round 3",
                 "startsAt": self.live_ms},
                {"id": "round-future", "name": "Round 4",
                 "startsAt": self.future_ms},
            ],
        }]
        self.finished_round = {
            "round": {"id": "round-final", "finished": True,
                      "startsAt": self.past_ms},
            "games": [
                {
                    "id": "gameA1b2C3d4",
                    "status": "1-0",
                    "players": [
                        {"name": "Magnus Carlsen", "rating": 2855},
                        {"name": "Hikaru Nakamura", "rating": 2790},
                    ],
                },
                {
                    "id": "gameB2c3D4e5",
                    "status": "½-½",
                    "players": [
                        {"name": "Ian Nepomniachtchi", "rating": 2750},
                        {"name": "Ding Liren", "rating": 2780},
                    ],
                },
            ],
        }
        self.live_round = {
            "round": {"id": "round-live", "startsAt": self.live_ms},
            "games": [
                {
                    "id": "gameC3d4E5f6",
                    "status": "*",
                    "players": [
                        {"name": "Viswanathan Anand", "rating": 2710},
                        {"name": "Levon Aronian", "rating": 2730},
                    ],
                },
            ],
        }

    def test_broadcasts_ndjson_parses_into_rounds(self):
        rounds = chess_client.broadcast_rounds(self.broadcasts)
        self.assertEqual(
            [(r["id"], r["tournament"]) for r in rounds],
            [
                ("round-final", "Tata Steel Chess"),
                ("round-live", "Tata Steel Chess"),
                ("round-future", "Tata Steel Chess"),
            ],
        )
        self.assertTrue(rounds[0]["started"])
        self.assertFalse(rounds[2]["started"])

    def test_broadcast_without_tour_name_falls_back_to_menu_league(self):
        rounds = chess_client.broadcast_rounds(
            [{"rounds": [{"id": "r1", "startsAt": self.past_ms}]}]
        )
        self.assertEqual(
            rounds,
            [{
                "id": "r1",
                "tournament": config.CHESS_MENU_LEAGUE,
                "starts_at_ms": self.past_ms,
                "started": True,
            }],
        )

    def test_round_games_normalize_status_and_ratings(self):
        games = chess_client.parse_round_games(self.finished_round)
        self.assertEqual(len(games), 2)
        self.assertEqual(games[0]["result"], "1-0")
        self.assertEqual(games[1]["result"], "1/2-1/2")
        self.assertEqual(games[0]["white"], "Magnus Carlsen")
        self.assertEqual(games[0]["white_elo"], 2855)
        self.assertEqual(games[0]["black_elo"], 2790)

    def test_round_games_without_two_players_are_skipped(self):
        payload = {
            "games": [{"id": "g1", "status": "*", "players": [{}]}],
        }
        self.assertEqual(chess_client.parse_round_games(payload), [])

    def test_completed_games_parse_into_history_rows(self):
        game = chess_client.parse_round_games(self.finished_round)[0]
        row = chess_client.history_row(
            game,
            "Tata Steel Chess",
            datetime(2025, 11, 1).date(),
            datetime(2026, 2, 1).date(),
            datetime(2026, 1, 15, 13, tzinfo=timezone.utc),
        )
        self.assertEqual(row[0], "chess")
        self.assertEqual(row[1], datetime(2026, 1, 15).date())
        self.assertEqual(row[2:4], ("Magnus Carlsen", "Hikaru Nakamura"))
        self.assertEqual(row[4:7], (1, 0, "home"))
        self.assertEqual(row[7], "Tata Steel Chess")

    def test_draw_game_keeps_a_shared_score_and_draw_winner(self):
        game = chess_client.parse_round_games(self.finished_round)[1]
        row = chess_client.history_row(
            game,
            "Tata Steel Chess",
            datetime(2025, 11, 1).date(),
            datetime(2026, 2, 1).date(),
            datetime(2026, 1, 15, 13, tzinfo=timezone.utc),
        )
        self.assertEqual(row[4:7], (1, 1, "draw"))

    def test_ongoing_or_out_of_window_games_are_skipped(self):
        ongoing = chess_client.parse_round_games(self.live_round)[0]
        self.assertIsNone(
            chess_client.history_row(
                ongoing,
                "Tata Steel Chess",
                datetime(2025, 11, 1).date(),
                datetime(2026, 2, 1).date(),
                datetime(2026, 1, 16, 12, tzinfo=timezone.utc),
            )
        )
        finished = chess_client.parse_round_games(self.finished_round)[0]
        self.assertIsNone(
            chess_client.history_row(
                finished,
                "Tata Steel Chess",
                datetime(2026, 2, 1).date(),
                datetime(2026, 2, 1).date(),
                datetime(2026, 1, 15, 13, tzinfo=timezone.utc),
            )
        )

    def test_live_game_parses_into_schedule_row_with_elo_records(self):
        refreshed_at = datetime(2026, 1, 16, 12, 30, tzinfo=timezone.utc)
        game = chess_client.parse_round_games(self.live_round)[0]
        row = chess_client.schedule_row(
            game,
            "Tata Steel Chess",
            refreshed_at,
            datetime(2026, 1, 16, 12, tzinfo=timezone.utc),
            "https://lichess.org/broadcast/-/-/round-live",
        )
        self.assertEqual(row[0], "gameC3d4E5f6")
        self.assertEqual(row[1:3], ("chess", "Tata Steel Chess"))
        self.assertEqual(
            row[3], datetime(2026, 1, 16, 12, tzinfo=timezone.utc)
        )
        self.assertEqual(row[4:6], ("Viswanathan Anand", "Levon Aronian"))
        self.assertEqual(row[6:8], ("Эло 2710", "Эло 2730"))
        self.assertEqual(
            row[8], "https://lichess.org/broadcast/-/-/round-live"
        )

    def test_round_url_points_to_the_public_broadcast_page(self):
        self.assertEqual(
            chess_client.round_url("round-live"),
            f"{chess_client.BASE_URL}/broadcast/-/-/round-live",
        )
        self.assertIsNone(chess_client.round_url(""))
        self.assertIsNone(chess_client.round_url(None))

    def test_finished_game_is_not_a_schedule_row(self):
        refreshed_at = datetime(2026, 1, 15, 14, tzinfo=timezone.utc)
        game = chess_client.parse_round_games(self.finished_round)[0]
        self.assertIsNone(
            chess_client.schedule_row(
                game,
                "Tata Steel Chess",
                refreshed_at,
                datetime(2026, 1, 15, 13, tzinfo=timezone.utc),
            )
        )

    def test_fetchers_hit_broadcast_and_round_endpoints(self):
        payloads = {
            "round-final": self.finished_round,
            "round-live": self.live_round,
            "round-future": {"round": {}, "games": []},
        }

        def fake_request(path, session=None):
            if path == "/api/broadcast":
                return "\n".join(json.dumps(b) for b in self.broadcasts)
            for round_id, payload in payloads.items():
                if path.endswith(f"/-/-/{round_id}"):
                    return json.dumps(payload)
            raise AssertionError(f"Unexpected path: {path}")

        with (
            patch.object(
                chess_client, "_request", side_effect=fake_request
            ) as request,
            patch.object(
                chess_client, "add_match_results", return_value=0
            ) as save_results,
            patch.object(
                chess_client, "save_current_matches"
            ) as save_matches,
        ):
            chess_client.fetch_and_save_chess_history(
                now=datetime(2026, 1, 17, tzinfo=timezone.utc)
            )
            chess_client.fetch_and_save_chess_upcoming(
                days_ahead=7,
                now=datetime(2026, 1, 16, 12, 30, tzinfo=timezone.utc),
            )

        paths = [call.args[0] for call in request.call_args_list]
        self.assertEqual(paths.count("/api/broadcast"), 2)
        self.assertTrue(
            any(path.endswith("/-/-/round-final") for path in paths)
        )
        self.assertTrue(
            any(path.endswith("/-/-/round-live") for path in paths)
        )
        save_results.assert_called_once()
        save_matches.assert_called_once()
        saved_rows = save_matches.call_args.args[0]
        self.assertEqual(
            [(row[0], row[4], row[5]) for row in saved_rows],
            [("gameC3d4E5f6", "Viswanathan Anand", "Levon Aronian")],
        )
        # Every schedule row carries the public page of its round.
        self.assertEqual(
            {row[8] for row in saved_rows},
            {chess_client.round_url("round-live")},
        )

    def test_fetchers_swallow_broadcast_failures(self):
        with (
            patch.object(
                chess_client,
                "_request",
                side_effect=RuntimeError("offline"),
            ),
            patch.object(chess_client, "add_match_results") as save_results,
            patch.object(chess_client, "save_current_matches") as save_matches,
        ):
            self.assertEqual(chess_client.fetch_and_save_chess_history(), 0)
            self.assertEqual(
                chess_client.fetch_and_save_chess_upcoming(days_ahead=7), 0
            )
        save_results.assert_not_called()
        save_matches.assert_not_called()


class ChessEloModelTests(unittest.TestCase):
    def test_expected_score_midpoint_and_symmetry(self):
        self.assertEqual(predictor.expected_score_from_elo(0), 0.5)
        self.assertAlmostEqual(
            predictor.expected_score_from_elo(400)
            + predictor.expected_score_from_elo(-400),
            1.0,
        )

    def test_expected_score_matches_reference_value(self):
        self.assertAlmostEqual(
            predictor.expected_score_from_elo(400),
            1 / (1 + 10 ** (-400 / 400)),
            places=9,
        )
        self.assertIsNone(predictor.expected_score_from_elo(None))

    def test_chess_probabilities_sum_to_one_and_favor_white(self):
        probabilities = predictor.chess_outcome_probabilities(2750, 2750)
        self.assertAlmostEqual(sum(probabilities.values()), 1.0)
        self.assertGreater(probabilities["home"], probabilities["away"])
        self.assertAlmostEqual(
            probabilities["draw"], predictor.CHESS_BASE_DRAW_RATE
        )

    def test_white_bonus_shrinks_against_a_higher_rated_opponent(self):
        probabilities = predictor.chess_outcome_probabilities(2700, 2850)
        self.assertAlmostEqual(sum(probabilities.values()), 1.0)
        self.assertGreater(probabilities["away"], probabilities["home"])

    def test_extreme_draw_rate_clamps_decisive_outcomes(self):
        probabilities = predictor.chess_outcome_probabilities(
            2600, 2600, draw_rate=0.9
        )
        self.assertAlmostEqual(sum(probabilities.values()), 1.0)
        self.assertGreaterEqual(probabilities["home"], 0)
        self.assertGreaterEqual(probabilities["away"], 0)
        self.assertAlmostEqual(
            probabilities["draw"],
            1 - probabilities["home"] - probabilities["away"],
        )

    def test_invalid_inputs_return_no_probabilities(self):
        self.assertIsNone(predictor.chess_outcome_probabilities(None, 2700))
        self.assertIsNone(predictor.chess_outcome_probabilities(2700, "x"))
        self.assertIsNone(predictor.chess_outcome_probabilities(2700, 2700, draw_rate=1.5))

    def test_generate_markets_builds_three_chess_outcomes(self):
        markets = predictor.generate_markets(
            "chess",
            "Magnus Carlsen",
            "Hikaru Nakamura",
            home_record="Эло 2855",
            away_record="Эло 2790",
        )
        self.assertEqual(
            [market["selection"] for market in markets],
            ["home", "draw", "away"],
        )
        self.assertAlmostEqual(
            sum(market["model_prob"] for market in markets), 1.0
        )
        self.assertIn("Победа белых", markets[0]["outcome"])
        self.assertEqual(markets[1]["outcome"], "Ничья (Х)")
        self.assertIn("Победа чёрных", markets[2]["outcome"])

    def test_generate_markets_needs_both_elo_ratings(self):
        self.assertEqual(
            predictor.generate_markets(
                "chess",
                "Magnus Carlsen",
                "Hikaru Nakamura",
                home_record="Эло 2855",
                away_record=None,
            ),
            [],
        )

    def test_analyze_match_blends_elo_model_with_the_line(self):
        odds_rows = [
            {
                "external_event_id": "gameA1b2C3d4",
                "sport": "chess",
                "league_name": "Lichess",
                "home_team": "Magnus Carlsen",
                "away_team": "Hikaru Nakamura",
                "bookmaker_key": "b1",
                "bookmaker": "Book",
                "market_type": "moneyline",
                "market_line": 0.0,
                "selection": selection,
                "odds": odds,
                "last_updated_at": datetime(
                    2026, 1, 15, tzinfo=timezone.utc
                ),
            }
            for selection, odds in (
                ("home", 2.0), ("draw", 3.5), ("away", 4.0)
            )
        ]
        results = predictor.analyze_match(
            "chess",
            "Magnus Carlsen",
            "Hikaru Nakamura",
            odds_rows,
            home_record="Эло 2800",
            away_record="Эло 2800",
            strategy_mode="balanced",
        )
        self.assertEqual(len(results), 3)
        by_selection = {
            result["selection"]: result for result in results
        }
        base = predictor.chess_outcome_probabilities(2800, 2800)
        self.assertAlmostEqual(
            by_selection["home"]["model_prob"],
            predictor._blend_market_probability(
                base["home"], 0.0, (1 / 2.0) / (1 / 2.0 + 1 / 3.5 + 1 / 4.0)
            ),
            places=9,
        )
        self.assertEqual(
            by_selection["draw"]["outcome"], "Ничья (Х)"
        )
        self.assertIsNotNone(by_selection["home"]["ev"])

    def test_chess_analysis_summary_compares_ratings_and_colors(self):
        summary = predictor.generate_match_analysis_summary(
            "chess",
            "Magnus Carlsen",
            "Hikaru Nakamura",
            None,
            None,
            [],
            home_record="Эло 2855",
            away_record="Эло 2790",
        )
        self.assertIn("Эло 2855", summary)
        self.assertIn("белые", summary)
        self.assertIn("+35", summary)
        self.assertIn("формой", summary)
        self.assertIn("личной серии", summary)

    def test_chess_analysis_summary_without_elo_mentions_line(self):
        summary = predictor.generate_match_analysis_summary(
            "chess",
            "Magnus Carlsen",
            "Hikaru Nakamura",
            None,
            None,
            [],
        )
        self.assertIn("рейтинги Эло соперников неизвестны", summary)


class ChessFormModelTests(unittest.TestCase):
    def test_form_score_uses_wins_plus_half_draws(self):
        self.assertAlmostEqual(
            predictor._chess_form_score(
                {"wins": 3, "draws": 1, "losses": 1, "games": 5}
            ),
            0.7,
        )
        self.assertIsNone(predictor._chess_form_score(None))
        self.assertIsNone(predictor._chess_form_score({"games": 0}))

    def test_form_adjustment_contrasts_recent_results(self):
        home = {"wins": 5, "draws": 0, "losses": 0, "games": 5}
        away = {"wins": 0, "draws": 0, "losses": 5, "games": 5}
        self.assertAlmostEqual(
            predictor._chess_form_elo_adjustment(home, away),
            predictor.CHESS_FORM_ELO_BONUS,
        )
        self.assertAlmostEqual(
            predictor._chess_form_elo_adjustment(home, dict(home)), 0.0
        )

    def test_form_adjustment_treats_missing_history_as_average(self):
        home = {"wins": 5, "draws": 0, "losses": 0, "games": 5}
        self.assertAlmostEqual(
            predictor._chess_form_elo_adjustment(home, None),
            0.5 * predictor.CHESS_FORM_ELO_BONUS,
        )
        self.assertAlmostEqual(
            predictor._chess_form_elo_adjustment(None, None), 0.0
        )

    def test_dynamic_draw_rate_ignores_empty_history(self):
        self.assertAlmostEqual(
            predictor._chess_dynamic_draw_rate(None, None),
            predictor.CHESS_BASE_DRAW_RATE,
        )

    def test_dynamic_draw_rate_pools_recent_games_and_clamps(self):
        two_draws = {"wins": 2, "draws": 2, "losses": 1, "games": 5}
        no_games = {"wins": 0, "draws": 0, "losses": 0, "games": 0}
        base = predictor.CHESS_BASE_DRAW_RATE
        smoothing = predictor.CHESS_DRAW_RATE_SMOOTHING
        self.assertAlmostEqual(
            predictor._chess_dynamic_draw_rate(two_draws, no_games),
            (2 + base * smoothing) / (5 + smoothing),
        )
        self.assertAlmostEqual(
            predictor._chess_dynamic_draw_rate(
                {"wins": 0, "draws": 5, "losses": 0, "games": 5}, None
            ),
            predictor.CHESS_DRAW_RATE_MAX,
        )

    def test_series_adjustment_scales_net_wins_with_cap(self):
        self.assertAlmostEqual(
            predictor._chess_series_elo_adjustment(
                {"home_wins": 1, "away_wins": 1, "draws": 2, "games": 4}
            ),
            0.0,
        )
        self.assertAlmostEqual(
            predictor._chess_series_elo_adjustment(
                {"home_wins": 2, "away_wins": 0, "draws": 0, "games": 2}
            ),
            2 * predictor.CHESS_SERIES_GAME_ELO,
        )
        self.assertAlmostEqual(
            predictor._chess_series_elo_adjustment(
                {"home_wins": 9, "away_wins": 0, "draws": 0, "games": 9}
            ),
            predictor.CHESS_SERIES_MAX_GAMES * predictor.CHESS_SERIES_GAME_ELO,
        )
        self.assertAlmostEqual(predictor._chess_series_elo_adjustment(None), 0.0)

    def test_chess_probability_applies_form_and_series(self):
        forms = (
            {"wins": 4, "draws": 1, "losses": 0, "games": 5},
            {"wins": 0, "draws": 0, "losses": 5, "games": 5},
        )
        h2h = {"home_wins": 2, "away_wins": 0, "draws": 0, "games": 2}
        with (
            patch.object(
                predictor,
                "get_chess_player_form",
                side_effect=list(forms),
            ) as form_lookup,
            patch.object(
                predictor, "get_chess_h2h_series", return_value=h2h
            ) as h2h_lookup,
        ):
            probabilities = predictor._chess_probability(
                "Эло 2800", "Эло 2800", "Player A", "Player B"
            )

        self.assertEqual(form_lookup.call_count, 2)
        h2h_lookup.assert_called_once_with("Player A", "Player B")
        base = predictor.chess_outcome_probabilities(2800, 2800)
        self.assertGreater(probabilities["home"], base["home"])
        self.assertLess(probabilities["away"], base["away"])
        elo_shift = (
            predictor._chess_form_elo_adjustment(*forms)
            + predictor._chess_series_elo_adjustment(h2h)
        )
        self.assertAlmostEqual(
            probabilities["home"],
            predictor.chess_outcome_probabilities(
                2800 + elo_shift,
                2800,
                draw_rate=predictor._chess_dynamic_draw_rate(*forms),
            )["home"],
        )

    def test_chess_probability_survives_database_failures(self):
        base = predictor._chess_probability("Эло 2800", "Эло 2800")
        with patch.object(
            predictor,
            "get_chess_player_form",
            side_effect=ConnectionError("db down"),
        ):
            probabilities = predictor._chess_probability(
                "Эло 2800", "Эло 2800", "Player A", "Player B"
            )
        self.assertEqual(probabilities, base)

    def test_chess_probability_without_names_skips_the_database(self):
        with patch.object(
            predictor,
            "get_chess_player_form",
            side_effect=AssertionError("form lookup needs team names"),
        ):
            probabilities = predictor._chess_probability(
                "Эло 2800", "Эло 2800"
            )
        self.assertAlmostEqual(
            probabilities["draw"], predictor.CHESS_BASE_DRAW_RATE
        )


class TennisModelTests(unittest.TestCase):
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
            patch.object(
                data_collector, "fetch_and_save_chess_history", return_value=0
            ),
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
            patch.object(
                odds_collector, "fetch_and_save_chess_upcoming",
                return_value=0,
            ),
        ):
            odds_collector.fetch_and_save_upcoming_odds(
                days_ahead=1, enabled_leagues=["tennis/atp"]
            )

        requested = {call.args[0] for call in fetch.call_args_list}
        self.assertEqual(requested, {"tennis/atp"})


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
                    "event-2", "chess", "Lichess", scheduled_at,
                    "White", "Black", None, None,
                    "https://lichess.org/broadcast/-/-/round-live",
                    updated_at,
                ),
            ])

            self.assertEqual(len(database.get_upcoming_matches()), 2)
            self.assertEqual(
                [row["external_event_id"]
                 for row in database.get_upcoming_matches(sport="chess")],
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

            url = "https://lichess.org/broadcast/-/-/round-live"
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


class ChessFormQueryTests(unittest.TestCase):
    def _seed_games(self):
        database.add_match_results([
            ("chess", date(2026, 12, 1), "Player A", "Player B", 1, 0, "home", "Lichess"),
            ("chess", date(2026, 12, 2), "Player B", "Player A", 1, 0, "home", "Lichess"),
            ("chess", date(2026, 12, 3), "Player A", "Player B", 1, 1, "draw", "Lichess"),
            ("chess", date(2026, 12, 4), "Player A", "Player C", 0, 1, "away", "Lichess"),
        ])

    def test_player_form_counts_orientation_aware_results(self):
        with _temp_database():
            self._seed_games()
            form = database.get_chess_player_form("Player A")

        self.assertEqual(
            form,
            {"wins": 1, "draws": 1, "losses": 2, "games": 4},
        )

    def test_player_form_respects_the_last_n_window(self):
        with _temp_database():
            self._seed_games()
            form = database.get_chess_player_form("Player A", last_n=2)

        # Only the two most recent games count: a loss and a draw.
        self.assertEqual(
            form,
            {"wins": 0, "draws": 1, "losses": 1, "games": 2},
        )

    def test_player_form_without_games_returns_none(self):
        with _temp_database():
            self.assertIsNone(database.get_chess_player_form("Nobody"))

    def test_h2h_series_orients_score_to_the_fixture(self):
        with _temp_database():
            self._seed_games()
            series = database.get_chess_h2h_series("Player A", "Player B")

        self.assertEqual(
            series,
            {"home_wins": 1, "away_wins": 1, "draws": 1, "games": 3},
        )

    def test_h2h_series_without_mutual_games_returns_none(self):
        with _temp_database():
            self._seed_games()
            self.assertIsNone(
                database.get_chess_h2h_series("Player B", "Player C")
            )

    def test_form_queries_require_an_initialized_database(self):
        with (
            _temp_database(),
            patch.object(database, "_DB_INITIALIZED", False),
        ):
            with self.assertRaises(ConnectionError):
                database.get_chess_player_form("Player A")
            with self.assertRaises(ConnectionError):
                database.get_chess_h2h_series("Player A", "Player B")


class SourceHealthTests(unittest.TestCase):
    def setUp(self):
        source_health.reset()

    def tearDown(self):
        source_health.reset()

    def test_record_keeps_the_latest_event_per_source(self):
        ok_at = datetime(2026, 12, 5, 14, 2, tzinfo=timezone.utc)
        fail_at = datetime(2026, 12, 5, 13, 40, tzinfo=timezone.utc)

        source_health.record(source_health.ESPN, True, ok_at)
        source_health.record(source_health.LI_CHESS, False, fail_at)
        snapshot = source_health.snapshot()

        self.assertEqual(
            snapshot[source_health.ESPN],
            {"ok": True, "at": ok_at},
        )
        self.assertEqual(
            snapshot[source_health.LI_CHESS],
            {"ok": False, "at": fail_at},
        )

    def test_naive_moments_are_treated_as_utc(self):
        source_health.record(
            source_health.DATABASE, True, datetime(2026, 12, 5, 14, 0)
        )
        self.assertEqual(
            source_health.snapshot()[source_health.DATABASE]["at"],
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

    def test_lichess_failure_is_recorded_by_the_collector(self):
        with patch.object(
            chess_client,
            "_request",
            side_effect=RuntimeError("connection failed"),
        ):
            with self.assertRaises(RuntimeError):
                chess_client.fetch_broadcasts()

        self.assertFalse(
            source_health.snapshot()[source_health.LI_CHESS]["ok"]
        )

    def test_lichess_success_is_recorded_by_the_collector(self):
        payload = json.dumps({
            "tour": {"id": "tour-1", "name": "Tata Steel Chess"},
            "rounds": [],
        })
        with patch.object(
            chess_client, "_request", return_value=payload
        ):
            chess_client.fetch_broadcasts()

        self.assertTrue(
            source_health.snapshot()[source_health.LI_CHESS]["ok"]
        )


class MatchHistoryPersistenceTests(unittest.TestCase):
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
        with _temp_database() as db_path:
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
        view = Mock()
        card = {
            "sport": "football",
            "home_team": "Home",
            "away_team": "Away",
        }
        history = {"home_recent": [], "away_recent": [], "head_to_head": []}

        with (
            patch.object(gui, "get_team_recent_and_h2h", return_value=history),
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

    def test_selected_market_stake_is_shown_as_percent_of_deposit(self):
        view = object.__new__(event_card.EventCardView)
        view.app = SimpleNamespace(settings={"strategy_mode": "balanced"})
        view.app.theme_colors = {"positive": "green", "muted": "gray"}
        # _build always creates the advice widgets before _update_advice.
        view.advice_verdict = Mock()
        view.advice_outcome = Mock()
        view.advice_details = Mock()
        view.advice_probability = Mock()
        view.advice_ev = Mock()
        view.advice_stake = Mock()
        view.advice_note = Mock()
        view._apply_advice_theme = Mock()
        market = {
            "outcome": "Тотал больше 2.5",
            "model_prob": 0.6,
            "odds": 2.0,
            "ev": 0.2,
        }
        with patch.object(
            event_card, "recommended_kelly_fraction", return_value=0.025
        ):
            view._update_advice(market, 10000)

        view.advice_stake.configure.assert_called_once_with(
            text="Рекомендуемая ставка: 2.50% от депозита (250 ₽)"
        )

    def test_event_advice_shows_verdict_and_market_metrics_as_badges(self):
        view = object.__new__(event_card.EventCardView)
        view.app = SimpleNamespace(
            settings={"strategy_mode": "balanced"},
            theme_colors={
                "positive_badge": "green-tint",
                "positive": "green",
                "hero": "hero",
                "hero_border": "hero-border",
                "hero_text": "hero-text",
                "negative": "red",
                "negative_badge": "red-tint",
                "unpriced": "gray",
                "unpriced_badge": "gray-tint",
                "table": "table",
                "border": "border",
                "card": "card",
                "text": "text",
                "muted": "muted",
            },
        )
        view._advice_status_tag = "unpriced"
        view._advice_ev_positive = False
        view.advice_verdict = Mock()
        view.advice_outcome = Mock()
        view.advice_frame = Mock()
        view.advice_title = Mock()
        view.advice_details = Mock()
        view.advice_probability = Mock()
        view.advice_ev = Mock()
        view.advice_stake = Mock()
        view.advice_note = Mock()
        view._apply_advice_theme = event_card.EventCardView._apply_advice_theme.__get__(
            view, event_card.EventCardView
        )
        market = {
            "outcome": "Победа хозяев",
            "verdict": "✅ СТАВИТЬ",
            "odds": 2.1,
            "model_prob": 0.6,
            "ev": 0.12,
            "status_tag": "positive",
        }

        with patch.object(
            event_card, "recommended_kelly_fraction", return_value=0.025
        ):
            view._update_advice(market, 10000)

        view.advice_verdict.configure.assert_any_call(text="✅ СТАВИТЬ")
        view.advice_verdict.configure.assert_any_call(
            fg_color="green-tint", text_color="green"
        )
        view.advice_details.configure.assert_any_call(text="Коэфф.  2.10")
        view.advice_probability.configure.assert_any_call(
            text="Вероятность  60.0%"
        )
        view.advice_ev.configure.assert_any_call(
            text="EV  +12.0%", text_color="green"
        )
        view.advice_frame.configure.assert_called_once_with(
            fg_color="hero", border_color="hero-border"
        )

    def test_non_bet_advice_uses_neutral_card_background(self):
        view = object.__new__(event_card.EventCardView)
        view.app = SimpleNamespace(
            settings={"strategy_mode": "balanced"},
            theme_colors={
                "positive": "green",
                "positive_badge": "green-tint",
                "hero": "hero",
                "hero_border": "hero-border",
                "hero_text": "hero-text",
                "negative": "red",
                "negative_badge": "red-tint",
                "unpriced": "gray",
                "unpriced_badge": "gray-tint",
                "table": "neutral",
                "border": "border",
                "card": "card",
                "text": "text",
                "muted": "muted",
            },
        )
        view._advice_status_tag = "unpriced"
        view._advice_ev_positive = False
        view.advice_verdict = Mock()
        view.advice_outcome = Mock()
        view.advice_frame = Mock()
        view.advice_title = Mock()
        view.advice_details = Mock()
        view.advice_probability = Mock()
        view.advice_ev = Mock()
        view.advice_stake = Mock()
        view.advice_note = Mock()
        view._apply_advice_theme = event_card.EventCardView._apply_advice_theme.__get__(
            view, event_card.EventCardView
        )
        market = {
            "outcome": "Пропустить",
            "verdict": "⏭ ПРОПУСТИТЬ",
            "status_tag": "negative",
            "odds": 2.0,
            "model_prob": 0.4,
            "ev": -0.1,
        }

        with patch.object(
            event_card, "recommended_kelly_fraction", return_value=0
        ):
            view._update_advice(market, 1000)

        view.advice_frame.configure.assert_any_call(
            fg_color="neutral", border_color="border"
        )
        view.advice_verdict.configure.assert_any_call(
            fg_color="red-tint", text_color="red"
        )
        market.update({
            "outcome": "Нет оценки",
            "verdict": "⚠ НЕДОСТАТОЧНО ДАННЫХ",
            "status_tag": "unpriced",
            "odds": None,
            "model_prob": None,
            "ev": None,
        })
        with patch.object(
            event_card, "recommended_kelly_fraction", return_value=0
        ):
            view._update_advice(market, 1000)

        view.advice_verdict.configure.assert_any_call(
            fg_color="gray-tint", text_color="gray"
        )
        view.advice_frame.configure.assert_any_call(
            fg_color="neutral", border_color="border"
        )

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

            def insert(self, _parent, _index, values):
                self.insert_count += 1
                item = f"new-{self.insert_count}"
                self.rows[item] = values
                self.order.append(item)
                return item

            def item(self, item, option=None, **kwargs):
                if "values" in kwargs:
                    self.rows[item] = kwargs["values"]
                if option == "values":
                    return self.rows[item]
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
        current_match = {
            "sport": "football",
            "match_date": datetime(2026, 12, 5, 12, tzinfo=timezone.utc),
            "home_team": "Chelsea",
            "away_team": "Liverpool",
        }
        stale_key = filters.favorite_match_key(
            "hockey",
            datetime(2026, 12, 4, 12, tzinfo=timezone.utc),
            "Rangers",
            "Bruins",
        )
        future_key = filters.favorite_match_key(
            "basketball",
            datetime(2026, 12, 6, 12, tzinfo=timezone.utc),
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
    def test_init_creates_every_table_and_records_version_seven(self):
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

                version = connection.execute(
                    "SELECT MAX(version) FROM schema_version"
                ).fetchone()[0]
                self.assertEqual(version, 7)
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
        self.assertEqual(gui._theme_color("main", "dark"), "#0D1017")
        self.assertEqual(gui._theme_color("card", "dark"), "#141822")
        self.assertEqual(gui._theme_color("border", "dark"), "#232A3B")
        self.assertEqual(gui._theme_color("accent", "dark"), "#3B82F6")
        self.assertEqual(gui._theme_color("positive", "dark"), "#10B981")
        self.assertEqual(gui._theme_color("main", "light"), "#F4F6FA")
        self.assertEqual(gui._theme_color("card", "light"), "#FFFFFF")
        self.assertEqual(gui._theme_color("border", "light"), "#E2E8F0")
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

        self.assertEqual(ui_theme.tree_row_height(widget), 54)
        self.assertEqual(widget.tk.asserted_args, ("tk", "scaling"))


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
            fake_row("chess", "Tata Steel"),
        ]
        football = filters.filter_display_rows(rows, selected_sport="football")
        self.assertEqual(
            [row.sport for row in football], ["football"]
        )
        chess = filters.filter_display_rows(rows, selected_sport="chess")
        self.assertEqual([row.sport for row in chess], ["chess"])
        everything = filters.filter_display_rows(rows)
        self.assertEqual(len(everything), 3)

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
            "sport:basketball", "sport:ufc", "sport:chess", "sport:tennis",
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


class EventCardBroadcastLinkTests(unittest.TestCase):
    def test_broadcast_button_opens_the_saved_event_url(self):
        url = "https://lichess.org/broadcast/-/-/round-live"
        view = object.__new__(event_card.EventCardView)
        view.event_key = ("chess", "gameC3d4E5f6")
        view.initial_card = {"event_url": url}
        view.app = SimpleNamespace(event_cards={})

        with patch.object(event_card.webbrowser, "open") as open_url:
            view._open_broadcast_url()

        open_url.assert_called_once_with(url)

    def test_broadcast_button_without_url_does_nothing(self):
        view = object.__new__(event_card.EventCardView)
        view.event_key = ("football", "event-1")
        view.initial_card = {}
        view.app = SimpleNamespace(event_cards={})

        with patch.object(event_card.webbrowser, "open") as open_url:
            view._open_broadcast_url()

        open_url.assert_not_called()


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
            {"state": "normal", "text": "Обновить линию"},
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
            {"state": "normal", "text": "Обновить линию"},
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
            {"state": "normal", "text": "Обновить линию"},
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
            source_health.LI_CHESS, False, datetime(2026, 12, 5, 13, 40)
        )
        app = self._app()

        gui.BettingAdvisorApp._render_source_health(app)

        text = app.source_health_label.configure.call_args.kwargs["text"]
        self.assertIn("ESPN: ок", text)
        self.assertIn("Lichess: ошибка", text)
        self.assertIn("БД: —", text)

    def test_health_line_is_skipped_without_a_label(self):
        app = SimpleNamespace()

        gui.BettingAdvisorApp._render_source_health(app)

    def test_chess_filter_without_broadcasts_explains_the_empty_screen(self):
        app = self._app()
        app.selected_sport = "chess"
        app.matches = [
            {"sport": "football"},
        ]

        hint = gui.BettingAdvisorApp._empty_state_hint(app, [])

        self.assertIn("нет активных трансляций", hint)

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


if __name__ == "__main__":
    unittest.main()
