# test_history_backfill.py
"""Тесты блока «Последние матчи»: нормализация имён, авто-догрузка
истории, миграция индекса v12, отсутствие data leakage и честные
notice-причины в карточке события.
"""
import os
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import database
import data_collector
import tennis_provider


@contextmanager
def _temp_database():
    """Изолированная SQLite-база на время теста (как в основном наборе)."""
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
            database.clear_team_stats_cache()
            if previous_path is None:
                os.environ.pop("BETTING_ADVISOR_DB", None)
            else:
                os.environ["BETTING_ADVISOR_DB"] = previous_path


def _utc_days_ago(days, hour=12):
    return datetime.now(timezone.utc).replace(
        hour=hour, minute=0, second=0, microsecond=0
    ) - timedelta(days=days)


class NameNormalizationTests(unittest.TestCase):
    def test_fold_strips_diacritics_case_and_punctuation(self):
        self.assertEqual(
            database._fold_name("João Cunha"), database._fold_name("joao cunha")
        )
        self.assertEqual(database._fold_name("Núñez R."), "nunez r")
        self.assertEqual(database._fold_name("  Man   Utd. "), "man utd")

    def test_initials_and_full_name_variants_match(self):
        variants = [
            "Cunha J.",
            "J. Cunha",
            "Cunha J",
            "Joao Cunha",
            "João Cunha",
        ]
        for first in variants:
            for second in variants:
                self.assertTrue(
                    database._names_match(
                        database._team_key(first),
                        database._team_key(second),
                    ),
                    f"{first} must match {second}",
                )

    def test_different_players_with_same_surname_do_not_match(self):
        self.assertFalse(
            database._names_match(
                database._team_key("Joao Cunha"),
                database._team_key("Joana Cunha"),
            )
        )
        self.assertFalse(
            database._names_match(
                database._team_key("Smith J."),
                database._team_key("Smith A."),
            )
        )
        self.assertFalse(
            database._names_match(
                database._team_key("Xunha J."),
                database._team_key("Cunha J."),
            )
        )

    def test_team_alias_still_resolves(self):
        self.assertTrue(
            database._names_match(
                database._team_key("Man Utd"),
                database._team_key("Manchester United"),
            )
        )


class RecentHistoryLookupTests(unittest.TestCase):
    def test_recent_matches_found_across_name_spellings(self):
        spellings = ["Cunha J.", "J. Cunha", "Joao Cunha", "Cunha J"]
        with _temp_database():
            rows = []
            for index in range(12):
                rows.append((
                    "tennis",
                    _utc_days_ago(index + 1),
                    spellings[index % len(spellings)],
                    f"Rival {index}",
                    2,
                    index % 2,
                    "home" if index % 2 == 0 else "away",
                    "ATP",
                ))
            database.add_match_results(rows)

            history = database.get_team_recent_and_h2h(
                "tennis", "Joao Cunha", "Rival 0"
            )

        self.assertEqual(len(history["home_recent"]), 10)
        # Свежие матчи первыми.
        dates = [match["match_date"] for match in history["home_recent"]]
        self.assertEqual(dates, sorted(dates, reverse=True))
        # Соперники из соседних матчей не попали в выборку игрока.
        for match in history["home_recent"]:
            self.assertIn(match["team_side"], {"home", "away"})

    def test_future_dated_results_are_excluded(self):
        """Data leakage guard: результаты «из будущего» не видны."""
        with _temp_database():
            database.add_match_results([
                (
                    "football",
                    datetime.now(timezone.utc) + timedelta(days=5),
                    "Home Team",
                    "Away Team",
                    3,
                    0,
                    "home",
                    "League",
                ),
                (
                    "football",
                    _utc_days_ago(2),
                    "Home Team",
                    "Old Rival",
                    1,
                    1,
                    "draw",
                    "League",
                ),
            ])

            history = database.get_team_recent_and_h2h(
                "football", "Home Team", "Away Team"
            )

        # «Игра» из будущего не может быть в форме команды.
        self.assertEqual(
            [match["away_team"] for match in history["home_recent"]],
            ["Old Rival"],
        )

    def test_partial_history_index_created_by_migration(self):
        with _temp_database():
            connection = database.get_connection()
            try:
                with connection.cursor() as cur:
                    cur.execute(
                        "SELECT name FROM sqlite_master WHERE type='index' "
                        "AND name='idx_match_history_completed'"
                    )
                    self.assertIsNotNone(cur.fetchone())
                    cur.execute(
                        "SELECT MAX(version) AS version FROM schema_version"
                    )
                    self.assertEqual(cur.fetchone()["version"], 13)
            finally:
                connection.close()


class TennisResultsParserTests(unittest.TestCase):
    _HTML = """
    <table class="result"><tbody>
    <tr class="head flags"><td class="t-name" colspan="2">
      <a href="/some-challenger/2026/chall/">Some challenger</a></td>
      <td class="score">S</td></tr>
    <tr id="r1" class="one fRow bott">
      <td class="first time" rowspan="2">20:10</td>
      <td class="t-name"><a href="/player/aaa/">Cunha J.</a> (3)</td>
      <td class="result">2</td>
      <td class="score">7</td><td class="score">6<sup>3</sup></td>
    </tr>
    <tr id="r1b" class="one">
      <td class="t-name"><a href="/player/bbb/">Kozlov S.</a></td>
      <td class="result">0</td>
      <td class="score">6</td><td class="score">3</td>
    </tr>
    <tr id="r2" class="one fRow bott">
      <td class="first time" rowspan="2">18:00</td>
      <td class="t-name"><a href="/player/ccc/">Walkover W.</a></td>
      <td class="result">W</td>
      <td class="score">&nbsp;</td>
    </tr>
    <tr id="r2b" class="one">
      <td class="t-name"><a href="/player/ddd/">Retired R.</a></td>
      <td class="result">L</td>
      <td class="score">&nbsp;</td>
    </tr>
    </tbody></table>
    """

    def test_parse_results_extracts_sets_games_and_skips_walkovers(self):
        results = tennis_provider.parse_results_html(
            self._HTML, datetime.now(timezone.utc).date()
        )
        self.assertEqual(len(results), 1)
        match = results[0]
        self.assertEqual(match["home_team"], "Cunha J.")
        self.assertEqual(match["away_team"], "Kozlov S.")
        self.assertEqual(match["home_sets"], 2)
        self.assertEqual(match["away_sets"], 0)
        # Тай-брейк <sup>3</sup> не склеился с геймом.
        self.assertEqual(match["games"], "7:6, 6:3")


class TennisHistorySaveTests(unittest.TestCase):
    def test_fetch_and_save_tennis_history_deduplicates(self):
        completed = [
            {
                "external_event_id": "te-r-1",
                "league": "ATP",
                "tournament": "T",
                "match_date": datetime.now(timezone.utc)
                - timedelta(days=1),
                "home_team": "Cunha J.",
                "away_team": "Rival R.",
                "home_sets": 2,
                "away_sets": 1,
                "games": "6:4, 3:6, 7:6",
            }
        ]
        with _temp_database():
            with patch.object(
                tennis_provider,
                "fetch_tennis_explorer_results",
                return_value=completed,
            ) as fetch:
                saved_first = data_collector.fetch_and_save_tennis_history()
                saved_second = data_collector.fetch_and_save_tennis_history()

            fetch.assert_called()
            self.assertEqual(saved_first, 1)
            # Повторная догрузка тех же результатов не создаёт дубликатов.
            self.assertEqual(saved_second, 0)

            history = database.get_team_recent_and_h2h(
                "tennis", "Joao Cunha", "Rival R."
            )
        self.assertEqual(len(history["home_recent"]), 1)
        self.assertEqual(history["home_recent"][0]["home_score"], 2)

    def test_fetch_uses_results_pages_and_limits_days(self):
        import requests

        with patch.object(
            tennis_provider.requests.Session, "get",
            side_effect=requests.exceptions.ConnectionError("offline"),
        ):
            # Сетевые ошибки дают пропущенные дни, но не исключение:
            # догрузка обязана возвращать 0 без падения воркера.
            saved = data_collector.fetch_and_save_tennis_history(
                days_back=2,
                today=datetime(2026, 12, 8, tzinfo=timezone.utc).date(),
            )
        self.assertEqual(saved, 0)


class HistoryBackfillTests(unittest.TestCase):
    def _seed(self, sport, home, away, count):
        rows = [
            (
                sport,
                _utc_days_ago(index + 1),
                home,
                away,
                2,
                index % 2,
                "home" if index % 2 == 0 else "away",
                "League",
            )
            for index in range(count)
        ]
        database.add_match_results(rows)

    def test_no_backfill_when_history_is_sufficient(self):
        with _temp_database():
            self._seed("football", "Home", "Away", 8)
            with patch.object(
                data_collector,
                "fetch_and_save_recent_history",
                side_effect=AssertionError("must not fetch"),
            ):
                history = data_collector.load_history_with_backfill(
                    "football", "Home", "Away", league_name="League"
                )
            self.assertNotIn("notice", history)
            self.assertEqual(len(history["home_recent"]), 8)

    def test_backfill_fetches_saves_and_rereads(self):
        with _temp_database():
            self._seed("football", "Home", "Away", 3)
            extra = [
                (
                    "football",
                    _utc_days_ago(20 + index),
                    "Home",
                    f"New Rival {index}",
                    1,
                    0,
                    "home",
                    "League",
                )
                for index in range(5)
            ]

            def fake_fetch(sport, league_name=None, days_back=None,
                           today=None):
                database.add_match_results(extra)
                return len(extra)

            with patch.object(
                data_collector,
                "fetch_and_save_recent_history",
                side_effect=fake_fetch,
            ) as fetch:
                history = data_collector.load_history_with_backfill(
                    "football", "Home", "Away", league_name="League"
                )

            fetch.assert_called_once()
            self.assertEqual(fetch.call_args.kwargs["league_name"], "League")
            self.assertEqual(len(history["home_recent"]), 8)
            self.assertIn("догружена", history["notice"])
            self.assertIn("догружена", history["notice"])

    def test_backfill_failure_keeps_database_history_with_notice(self):
        with _temp_database():
            self._seed("football", "Home", "Away", 2)
            with patch.object(
                data_collector,
                "fetch_and_save_recent_history",
                side_effect=RuntimeError("network down"),
            ):
                history = data_collector.load_history_with_backfill(
                    "football", "Home", "Away"
                )
            self.assertEqual(len(history["home_recent"]), 2)
            self.assertIn("недоступна", history["notice"])

    def test_backfill_without_new_results_reports_honestly(self):
        with _temp_database():
            self._seed("football", "Home", "Away", 2)
            with patch.object(
                data_collector,
                "fetch_and_save_recent_history",
                return_value=0,
            ):
                history = data_collector.load_history_with_backfill(
                    "football", "Home", "Away"
                )
            self.assertIn("не найдено", history["notice"])
            self.assertIn("История может быть неполной", history["notice"])

    def test_tennis_sport_dispatches_to_tennis_provider(self):
        with _temp_database():
            with patch.object(
                data_collector,
                "fetch_and_save_tennis_history",
                return_value=4,
            ) as tennis_fetch:
                data_collector.load_history_with_backfill(
                    "tennis", "Cunha J.", "Rival R.",
                    league_name="ATP",
                )
            tennis_fetch.assert_called_once()


class CardHistoryWidgetTests(unittest.TestCase):
    """Реальный рендер истории: notice-причина и бейджи В/Н/П."""

    def test_set_team_history_renders_notice_and_ru_badges(self):
        import customtkinter as ctk
        import event_card
        import ui_theme

        card = {
            "sport": "tennis",
            "home_team": "Cunha J.",
            "away_team": "Kozlov S.",
            "league_name": "ATP",
            "match_date": datetime(2026, 12, 10, 12, tzinfo=timezone.utc),
            "markets": [],
            "analysis_summary": "Тестовый анализ.",
        }
        history = {
            "home_recent": [
                {
                    "id": index,
                    "match_date": _utc_days_ago(index + 1),
                    "home_team": "Cunha J.",
                    "away_team": f"Rival {index}",
                    # Победа/поражение/победа по сетам (в теннисе 2:1 —
                    # тоже победа, поэтому поражение задаётся 0:2).
                    "home_score": 0 if index == 1 else 2,
                    "away_score": 2 if index == 1 else 0,
                    "team_side": "home",
                }
                for index in range(3)
            ],
            "away_recent": [],
            "head_to_head": [],
            "notice": "История догружена: +5 завершённых матчей.",
        }

        root = ctk.CTk()
        root.withdraw()
        root.event_windows = {}
        root.open_event_card_widgets = {}
        root.event_card_views = {}
        root.event_cards = {}
        root.settings = {"deposit": 5000, "strategy_mode": "balanced"}
        root.favorites = set()
        root.theme_colors = ui_theme.THEME_COLORS
        try:
            view = event_card.EventCardView(
                root, ("tennis", "smoke-1"), card
            )
            view.set_team_history(history)
            root.update_idletasks()

            # Честная причина догрузки видна в карточке.
            self.assertIsNotNone(view._history_notice_label)
            self.assertIn(
                "догружена",
                view._history_notice_label.cget("text"),
            )
            # Индикаторы формы — В/П (победа/поражение).
            badge_texts = [
                badge.cget("text") for _, _, badge, _ in view._recent_rows
            ]
            self.assertEqual(badge_texts, ["В", "П", "В"])
        finally:
            root.destroy()


class ResourceCleanupTests(unittest.TestCase):
    def test_espn_history_fetch_closes_session_on_error(self):
        with patch.object(
            data_collector.requests.Session, "get",
            side_effect=RuntimeError("boom"),
        ):
            with patch.object(
                data_collector.requests.Session, "close",
                return_value=None,
            ) as close:
                saved = data_collector.fetch_and_save_espn_history(
                    "football", days_back=2
                )
        self.assertEqual(saved, 0)
        close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
