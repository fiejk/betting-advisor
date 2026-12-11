# test_v6_2_features.py
"""Юнит-тесты релиза v6.2.0.

Покрывают: резервный теннисный источник BetExplorer (парсер HTML и
подписи строк котировок), миграцию БД v13 с opening_odds, движение
линии (≥ 2%), поправку Диксона–Коулза и сбор ключей сигналов для
toast-уведомлений.
"""
import os
import sqlite3
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import database
import event_card
import filters
import odds_collector
import predictor
import tennis_provider
import ui_animations


@contextmanager
def _temp_database():
    """Isolated SQLite database file for the duration of a test."""
    with TemporaryDirectory() as tmp:
        previous_path = os.environ.get("BETTING_ADVISOR_DB")
        os.environ["BETTING_ADVISOR_DB"] = str(Path(tmp) / "test.db")
        try:
            database.clear_team_stats_cache()
            database.close_connection_pool()
            assert database.init_db(), "Temporary database failed to init."
            yield
        finally:
            database.close_connection_pool()
            if previous_path is None:
                os.environ.pop("BETTING_ADVISOR_DB", None)
            else:
                os.environ["BETTING_ADVISOR_DB"] = previous_path


_BETEXPLORER_SCHEDULE_HTML = """
<html><body><table><tr data-fro="0" data-dt="12,12,2026,19,10">
<td class="table-main__tt">
  <span class="table-main__time">19:10</span>
  <a href="/tennis/atp-singles/m25-doha/landaluce-m-cina-f/zBoov4QE/"
     class="table-main__teamsLink">
    <span class="table-main__teamLine table-main__teamLine--home">Landaluce M.</span>
    <span class="table-main__teamLine table-main__teamLine--away">Cina F.</span>
  </a>
</td>
<td class="table-main__odds"><span data-odd="1.32">1.32</span></td>
<td class="table-main__odds"><span data-odd="3.32">3.32</span></td>
</tr><tr data-fro="0" data-dt="12,12,2026,20,00">
<td class="table-main__tt">
  <span class="table-main__time">20:00</span>
  <a href="/tennis/challenger-men-doubles/rome/x-y-a-b/AAAA1111/"
     class="table-main__teamsLink">
    <span class="table-main__teamLine table-main__teamLine--home">X / Y</span>
    <span class="table-main__teamLine table-main__teamLine--away">A / B</span>
  </a>
</td>
<td class="table-main__odds"><span data-odd="1.50">1.50</span></td>
<td class="table-main__odds"><span data-odd="2.50">2.50</span></td>
</tr></table></body></html>
"""

_BETEXPLORER_RESULTS_HTML = """
<html><body><table><tr data-fro="0" data-dt="11,12,2026,18,30">
<td class="table-main__tt">
  <span class="table-main__time table-main__time--fin">FIN</span>
  <a href="/tennis/atp-singles/m25-doha/sakamoto-r-kumstat-j/BBBB2222/"
     class="table-main__teamsLink">
    <span class="table-main__teamLine table-main__teamLine--home"><strong>Sakamoto R.</strong></span>
    <span class="table-main__teamLine table-main__teamLine--away">Kumstat J.</span>
  </a>
</td>
<td class="table-main__result"><a href="#"><strong>0:2</strong></a></td>
<td class="table-main__partial">(1:4, 1:4, 1:4)</td>
<td class="table-main__odds"><span data-odd="2.10">2.10</span></td>
<td class="table-main__odds"><span data-odd="1.70">1.70</span></td>
</tr></table></body></html>
"""


class BetExplorerParsingTests(unittest.TestCase):
    """Парсер BetExplorer: расписание, результаты, фильтры."""

    def test_schedule_parses_singles_with_odds(self):
        matches = tennis_provider.parse_betexplorer_html(
            _BETEXPLORER_SCHEDULE_HTML, "schedule"
        )
        self.assertEqual(len(matches), 1)
        match = matches[0]
        self.assertEqual(match["external_event_id"], "be-zBoov4QE")
        self.assertEqual(match["league"], "ATP")
        self.assertEqual(match["home_team"], "Landaluce M.")
        self.assertEqual(match["away_team"], "Cina F.")
        self.assertEqual(match["odds_home"], 1.32)
        self.assertEqual(match["odds_away"], 3.32)
        self.assertIsNotNone(match["match_date"])

    def test_schedule_drops_doubles(self):
        matches = tennis_provider.parse_betexplorer_html(
            _BETEXPLORER_SCHEDULE_HTML, "schedule"
        )
        self.assertTrue(all(
            "/" not in match["home_team"] for match in matches
        ))

    def test_results_mode_ignores_schedule_rows(self):
        matches = tennis_provider.parse_betexplorer_html(
            _BETEXPLORER_SCHEDULE_HTML, "results"
        )
        self.assertEqual(matches, [])

    def test_results_parse_score_and_games(self):
        matches = tennis_provider.parse_betexplorer_html(
            _BETEXPLORER_RESULTS_HTML, "results"
        )
        self.assertEqual(len(matches), 1)
        match = matches[0]
        self.assertEqual(match["home_sets"], 0)
        self.assertEqual(match["away_sets"], 2)
        self.assertEqual(match["games"], "1:4, 1:4, 1:4")
        self.assertEqual(match["match_date"].tzinfo, timezone.utc)

    def test_invalid_mode_raises(self):
        with self.assertRaises(ValueError):
            tennis_provider.parse_betexplorer_html("", "other")


class BetExplorerOddsRowsTests(unittest.TestCase):
    """Котировки BetExplorer идут с честной подписью источника."""

    def test_odds_rows_use_source_override(self):
        match_time = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
        refreshed = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
        matches = [{
            "external_event_id": "be-zBoov4QE",
            "league": "ATP",
            "match_date": match_time,
            "home_team": "A",
            "away_team": "B",
            "odds_home": 1.32,
            "odds_away": 3.32,
        }]
        rows = odds_collector._build_tennis_provider_odds_rows(
            matches, refreshed,
            source_name=tennis_provider.SOURCE_NAME_BETEXPLORER,
            source_title=tennis_provider.SOURCE_TITLE_BETEXPLORER,
        )
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row[5], "betexplorer")
            self.assertEqual(row[6], "BetExplorer (резерв)")

    def test_default_rows_keep_tennis_explorer_source(self):
        match_time = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
        refreshed = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
        matches = [{
            "external_event_id": "te-1",
            "league": "ATP",
            "match_date": match_time,
            "home_team": "A",
            "away_team": "B",
            "odds_home": 1.5,
            "odds_away": 2.5,
        }]
        rows = odds_collector._build_tennis_provider_odds_rows(
            matches, refreshed
        )
        self.assertEqual(rows[0][5], tennis_provider.SOURCE_NAME)


class OpeningOdsDatabaseTests(unittest.TestCase):
    """Миграция v13: opening_odds переживает обновления линии."""

    def _odds_row(self, odds, updated_at):
        match_time = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
        return (
            "ev-1", "football", match_time, "Alpha", "Beta",
            "book", "Bookmaker", "moneyline", 0.0, "home",
            odds, updated_at, "League",
        )

    def test_opening_odds_not_overwritten(self):
        with _temp_database():
            t1 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
            t2 = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
            database.save_current_odds([self._odds_row(2.15, t1)])
            first = database.get_upcoming_odds("football")[0]
            self.assertAlmostEqual(first["opening_odds"], 2.15)
            database.save_current_odds([self._odds_row(1.88, t2)])
            second = database.get_upcoming_odds("football")[0]
            self.assertAlmostEqual(second["odds"], 1.88)
            self.assertAlmostEqual(second["opening_odds"], 2.15)

    def test_schema_version_13(self):
        with _temp_database():
            conn = database.get_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT COALESCE(MAX(version), 0) AS version "
                        "FROM schema_version"
                    )
                    self.assertEqual(cur.fetchone()["version"], 13)
            finally:
                conn.close()

    def test_migration_from_v12_adds_opening_odds(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old.db"
            conn = sqlite3.connect(db_path)
            conn.executescript("""
                CREATE TABLE schema_version (
                    version INTEGER PRIMARY KEY,
                    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO schema_version (version) VALUES (12);
                CREATE TABLE current_odds (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    external_event_id TEXT,
                    sport TEXT NOT NULL,
                    league_name TEXT NOT NULL DEFAULT 'Unknown',
                    match_date TIMESTAMP NOT NULL,
                    home_team TEXT NOT NULL,
                    away_team TEXT NOT NULL,
                    bookmaker_key TEXT NOT NULL,
                    bookmaker TEXT NOT NULL,
                    market_type TEXT NOT NULL DEFAULT 'moneyline',
                    market_line REAL NOT NULL DEFAULT 0,
                    selection TEXT NOT NULL DEFAULT 'home',
                    odds REAL,
                    home_odds REAL,
                    away_odds REAL,
                    draw_odds REAL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_updated_at TIMESTAMP NOT NULL DEFAULT
                        CURRENT_TIMESTAMP
                );
            """)
            conn.commit()
            conn.close()
            previous_path = os.environ.get("BETTING_ADVISOR_DB")
            os.environ["BETTING_ADVISOR_DB"] = str(db_path)
            try:
                database.close_connection_pool()
                self.assertTrue(database.init_db())
                raw = sqlite3.connect(db_path)
                try:
                    version = raw.execute(
                        "SELECT MAX(version) FROM schema_version"
                    ).fetchone()[0]
                    columns = {
                        row[1] for row in raw.execute(
                            "PRAGMA table_info(current_odds)"
                        )
                    }
                finally:
                    raw.close()
                self.assertEqual(version, 13)
                self.assertIn("opening_odds", columns)
            finally:
                database.close_connection_pool()
                if previous_path is None:
                    os.environ.pop("BETTING_ADVISOR_DB", None)
                else:
                    os.environ["BETTING_ADVISOR_DB"] = previous_path


class OddsMovementDisplayTests(unittest.TestCase):
    """Движение линии показывается при изменении ≥ 2%."""

    def test_event_card_movement_suffix(self):
        market = {"opening_odds": 2.15}
        suffix = event_card._movement_suffix(market, 1.88)
        self.assertIsNotNone(suffix)
        self.assertIn("2.15", suffix)
        self.assertIn("1.88", suffix)
        self.assertIn("↓", suffix)

    def test_event_card_up_movement(self):
        suffix = event_card._movement_suffix({"opening_odds": 1.85}, 2.05)
        self.assertIsNotNone(suffix)
        self.assertIn("↑", suffix)

    def test_event_card_small_change_hidden(self):
        self.assertIsNone(
            event_card._movement_suffix({"opening_odds": 2.00}, 2.01)
        )

    def test_event_card_no_opening(self):
        self.assertIsNone(event_card._movement_suffix({}, 1.88))

    def test_display_row_arrow(self):
        match = {
            "sport": "football",
            "external_event_id": "ev-1",
            "home_team": "Alpha",
            "away_team": "Beta",
            "league_name": "League",
            "match_date": datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc),
        }
        result = {
            "outcome": "П1", "market_type": "moneyline",
            "market_line": 0.0, "selection": "home",
            "odds": 1.88, "opening_odds": 2.15,
            "verdict": "● СТАВИТЬ", "bookmaker": "Book",
            "model_prob": 0.6, "ev": 0.1,
        }
        row = filters.prepare_display_row(match, result, 0, {"football": "Футбол"})
        self.assertEqual(row.odds_label, "1.88 ↓")

    def test_display_row_no_arrow_without_movement(self):
        match = {
            "sport": "football",
            "external_event_id": "ev-1",
            "home_team": "Alpha",
            "away_team": "Beta",
            "league_name": "League",
            "match_date": datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc),
        }
        result = {
            "outcome": "П1", "market_type": "moneyline",
            "market_line": 0.0, "selection": "home",
            "odds": 2.00, "opening_odds": 2.00,
            "verdict": "WAIT", "bookmaker": "Book",
            "model_prob": 0.5, "ev": 0.0,
        }
        row = filters.prepare_display_row(match, result, 0, {"football": "Футбол"})
        self.assertEqual(row.odds_label, "2.00")


class DixonColesTests(unittest.TestCase):
    """Поправка Диксона–Коулза: сумма 1.0, ничьи поднимаются."""

    @staticmethod
    def _poisson(rate, maximum=9):
        return [
            rate ** goals * predictor.math.exp(-rate)
            / predictor.math.factorial(goals)
            for goals in range(maximum + 1)
        ]

    def test_sum_stays_one(self):
        home = self._poisson(2.7)
        away = self._poisson(2.3)
        base = predictor._score_matrix(home, away)
        adjusted = predictor._apply_dixon_coles(
            base, 2.7, 2.3, predictor.DC_RHO_FOOTBALL
        )
        self.assertAlmostEqual(sum(sum(row) for row in adjusted), 1.0)

    def test_draws_boosted(self):
        home = self._poisson(2.7)
        away = self._poisson(2.3)
        base = predictor._score_matrix(home, away)
        adjusted = predictor._apply_dixon_coles(
            base, 2.7, 2.3, predictor.DC_RHO_FOOTBALL
        )
        self.assertGreater(adjusted[0][0], base[0][0])
        self.assertGreater(adjusted[1][1], base[1][1])
        self.assertLess(adjusted[1][0], base[1][0])
        self.assertLess(adjusted[0][1], base[0][1])

    def test_extreme_rho_still_normalizes(self):
        home = self._poisson(5.0)
        away = self._poisson(5.0)
        base = predictor._score_matrix(home, away)
        adjusted = predictor._apply_dixon_coles(base, 5.0, 5.0, 0.9)
        self.assertAlmostEqual(sum(sum(row) for row in adjusted), 1.0)

    def test_zero_matrix_returns_original(self):
        self.assertEqual(
            predictor._apply_dixon_coles([], 1.0, 1.0, -0.05), []
        )


class SignalToastKeysTests(unittest.TestCase):
    """Сбор ключей сигналов для toast-уведомлений."""

    def test_collect_current_signal_keys(self):
        app = SimpleNamespace(event_cards={
            ("football", "ev-1"): {
                "markets": [
                    {"verdict": "● СТАВИТЬ", "market_type": "moneyline",
                     "market_line": 0.0, "selection": "home"},
                    {"verdict": "WAIT", "market_type": "total",
                     "market_line": 2.5, "selection": "over"},
                ],
            },
            ("tennis", "ev-2"): {
                "markets": [
                    {"verdict": "⚠️ НЕДОСТАТОЧНО ДАННЫХ",
                     "market_type": "moneyline",
                     "market_line": 0.0, "selection": "home"},
                ],
            },
        })
        keys = gui_module.BettingAdvisorApp._collect_current_signal_keys(app)
        self.assertEqual(keys, {(
            ("football", "ev-1"), "moneyline", 0.0, "home"
        )})

    def test_toast_class_registered_in_ui_animations(self):
        self.assertTrue(hasattr(ui_animations, "SignalToast"))


# gui импортируется последним: тяжёлый модуль с customtkinter.
try:
    import gui as gui_module
except Exception:  # pragma: no cover - без дисплея/зависимостей
    gui_module = None


if __name__ == "__main__":
    unittest.main()
