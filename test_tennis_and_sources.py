# test_tennis_and_sources.py
"""Тесты теннисного источника, fallback-цепочки, защиты UFC и source_health.

Регрессионный тест NameError (build_main_advice в gui), разбор HTML
Tennis Explorer, сценарии недоступности источников, дедупликация,
поведение UFC без линии БК и поля диагностики источников.
"""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import gui
import odds_collector
import predictor
import source_health
import tennis_provider

from test_admission_gates import _temp_database


class GuiImportRegressionTests(unittest.TestCase):
    """Регрессия: NameError 'build_main_advice' при обновлении линии."""

    def test_gui_imports_build_main_advice(self):
        self.assertTrue(hasattr(gui, "build_main_advice"))
        self.assertIs(gui.build_main_advice, predictor.build_main_advice)

    def test_gui_has_no_undefined_names_in_advice_call(self):
        # Простейшая статическая проверка: имя, используемое в gui.py,
        # разрешается в модуле (import gui не падает — этого достаточно,
        # NameError возникал на этапе выполнения строки 4058).
        source = open(gui.__file__, encoding="utf-8").read()
        self.assertIn("build_main_advice(", source)
        self.assertIn("build_main_advice,\n", source)


class TennisProviderParserTests(unittest.TestCase):
    """Разбор HTML Tennis Explorer (реальная структура страницы)."""

    HTML = """
    <table><tbody>
    <tr class="head flags"><td class="t-name" colspan="2">
      <a href="/next-gen-atp-finals/2026/atp-men/">Next Gen ATP Finals</a>
    </td></tr>
    <tr id="r10" class="one fRow bott">
      <td class="first time" rowspan="2">14:00<br /><img src="/i.gif" />
        <div class="streams"><a href="http://x/">1xBet</a></div></td>
      <td class="t-name"><a href="/player/kouame-d4969/">Kouame M.</a></td>
      <td class="course" rowspan="2">1.24</td>
      <td class="course" rowspan="2">3.73</td>
      <td class="icons" rowspan="2"><a href="/match-detail/?id=3398660">info</a></td>
    </tr>
    <tr id="r10b" class="one">
      <td class="t-name"><a href="/player/basile-67dd4/">Basile P.</a></td>
    </tr>
    <tr class="head flags"><td class="t-name" colspan="2">
      <a href="/monastir-3-challenger/2026/atp-men/">Monastir 3 challenger</a>
    </td></tr>
    <tr id="r11" class="two bott">
      <td class="first time" rowspan="2">09:00</td>
      <td class="t-name"><a href="/player/berrettini-j/">Berrettini J.</a></td>
      <td class="course" rowspan="2">3.84</td>
      <td class="course" rowspan="2">1.21</td>
      <td class="icons" rowspan="2"><a href="/match-detail/?id=3398996">info</a></td>
    </tr>
    <tr id="r11b" class="two">
      <td class="t-name"><a href="/player/lagutin-p/">Lagutin P.</a></td>
    </tr>
    <tr class="head flags"><td class="t-name" colspan="2">
      <a href="/monastir-3-challenger/2026/atp-men/?type=double">
        Monastir 3 challenger Doubles</a>
    </td></tr>
    <tr id="r12" class="one bott">
      <td class="first time" rowspan="2">11:00</td>
      <td class="t-name"><a href="/player/gonzalez-g/">Gonzalez G.</a></td>
      <td class="course" rowspan="2">2.10</td>
      <td class="course" rowspan="2">1.70</td>
      <td class="icons" rowspan="2"><a href="/match-detail/?id=3399100">info</a></td>
    </tr>
    <tr id="r12b" class="one">
      <td class="t-name"><a href="/player/pair-x/">Pair X.</a></td>
    </tr>
    </tbody></table>
    """

    DAY = datetime(2026, 12, 9).date()

    def test_parse_extracts_players_time_odds_and_id(self):
        matches = tennis_provider.parse_schedule_html(self.HTML, self.DAY)
        self.assertEqual(len(matches), 2)
        first = matches[0]
        self.assertEqual(first["home_team"], "Kouame M.")
        self.assertEqual(first["away_team"], "Basile P.")
        self.assertEqual(first["external_event_id"], "te-3398660")
        self.assertEqual(first["league"], "ATP")
        self.assertEqual(first["odds_home"], 1.24)
        self.assertEqual(first["odds_away"], 3.73)
        # 14:00 CET (декабрь, UTC+1) → 13:00 UTC.
        self.assertEqual(
            first["match_date"].isoformat(),
            "2026-12-09T13:00:00+00:00",
        )
        second = matches[1]
        self.assertEqual(second["league"], "Challenger")
        self.assertEqual(second["odds_home"], 3.84)

    def test_doubles_section_is_skipped(self):
        matches = tennis_provider.parse_schedule_html(self.HTML, self.DAY)
        self.assertNotIn("te-3399100", [m["external_event_id"] for m in matches])

    def test_empty_page_gives_no_matches(self):
        self.assertEqual(
            tennis_provider.parse_schedule_html("<html></html>", self.DAY),
            [],
        )

    def test_http_error_gives_no_matches(self):
        session = Mock()
        response = Mock(status_code=403)
        session.get.return_value = response
        matches = tennis_provider.fetch_tennis_explorer_matches(
            self.DAY, session=session, days_ahead=1
        )
        self.assertEqual(matches, [])
        self.assertEqual(session.get.call_count, 1)

    def test_network_error_gives_no_matches(self):
        import requests

        session = Mock()
        session.get.side_effect = requests.ConnectionError("down")
        matches = tennis_provider.fetch_tennis_explorer_matches(
            self.DAY, session=session, days_ahead=1
        )
        self.assertEqual(matches, [])

    def test_cet_summer_time_offset(self):
        # Летом CEST (UTC+2): 15:00 страницы → 13:00 UTC.
        matches = tennis_provider.parse_schedule_html(
            """
            <tr class="head flags"><td class="t-name" colspan="2">
              <a href="/x/2026/atp-men/">X</a></td></tr>
            <tr><td class="first time" rowspan="2">15:00</td>
            <td class="t-name"><a href="/player/a-1/">A B.</a></td></tr>
            <tr><td class="t-name"><a href="/player/c-2/">C D.</a></td></tr>
            """,
            datetime(2026, 7, 1).date(),
        )
        self.assertEqual(
            matches[0]["match_date"].isoformat(),
            "2026-07-01T13:00:00+00:00",
        )

    def test_dedupe_ignores_player_order_and_case(self):
        day = self.DAY
        base = dict(
            external_event_id="te-1",
            league="ATP",
            tournament="X",
            match_date=datetime(2026, 12, 9, 13, 0, tzinfo=timezone.utc),
            home_team="Kouame M.",
            away_team="Basile P.",
            odds_home=1.24,
            odds_away=3.73,
        )
        flipped = {
            **base,
            "external_event_id": "te-2",
            "home_team": "basile p.",
            "away_team": "KOUAME M.",
        }
        other_day = {
            **base,
            "external_event_id": "te-3",
            "match_date": datetime(2026, 12, 10, 13, 0, tzinfo=timezone.utc),
        }
        deduped = tennis_provider.dedupe_matches([base, flipped, other_day])
        self.assertEqual(len(deduped), 2)
        self.assertEqual(deduped[0]["external_event_id"], "te-1")


class TennisFallbackPipelineTests(unittest.TestCase):
    """Fallback-цепочка ESPN → Sofascore → Tennis Explorer в сборщике."""

    REFRESHED = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

    @staticmethod
    def _espn_event(event_id="c1", home="Novak Djokovic",
                    away="Jannik Sinner"):
        start = datetime.now(timezone.utc) + timedelta(hours=24)
        return {
            "id": "e1",
            "date": f"{start:%Y-%m-%dT%H:%M:%SZ}",
            "competitions": [{
                "id": event_id,
                "date": f"{start:%Y-%m-%dT%H:%M:%SZ}",
                "competitors": [
                    {"homeAway": "home", "order": 1,
                     "athlete": {"displayName": home}},
                    {"homeAway": "away", "order": 2,
                     "athlete": {"displayName": away}},
                ],
            }],
        }

    @staticmethod
    def _te_match(match_id="te-9", home="Coco Gauff",
                  away="Aryna Sabalenka", odds=(2.1, 1.75)):
        return {
            "external_event_id": match_id,
            "league": "WTA",
            "tournament": "Angers",
            "match_date": datetime.now(timezone.utc) + timedelta(hours=20),
            "home_team": home,
            "away_team": away,
            "odds_home": odds[0],
            "odds_away": odds[1],
        }

    def _run(self, espn_events, te_matches, sofa_error=False):
        saved_rows = []
        saved_odds = []
        with (
            patch.object(
                odds_collector, "_fetch_events",
                return_value=espn_events,
            ),
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(
                odds_collector, "save_current_matches",
                side_effect=lambda rows: saved_rows.extend(rows),
            ),
            patch.object(
                odds_collector, "save_current_odds",
                side_effect=lambda rows: (saved_odds.extend(rows), len(rows))[1],
            ),
            patch.object(odds_collector, "prune_stale_data"),
            patch.object(
                odds_collector, "fetch_sofa_tennis_events",
                side_effect=(
                    RuntimeError("feed down") if sofa_error else []
                ),
            ),
            patch.object(
                odds_collector.tennis_provider,
                "fetch_tennis_explorer_matches",
                return_value=te_matches,
            ),
        ):
            odds_collector.fetch_and_save_upcoming_odds(league="tennis/atp")
        return saved_rows, saved_odds

    def test_espn_empty_tennis_explorer_fills_schedule(self):
        saved_rows, saved_odds = self._run([], [self._te_match()])
        self.assertEqual([row[0] for row in saved_rows], ["te-9"])
        # Линия Tennis Explorer сохранена для попавшего в расписание.
        self.assertTrue(saved_odds)
        self.assertEqual(
            {row[5] for row in saved_odds}, {"tennisexplorer"}
        )

    def test_duplicate_match_not_doubled(self):
        espn_event = self._espn_event()
        te_duplicate = self._te_match(
            home="Jannik Sinner", away="Novak Djokovic"
        )
        saved_rows, saved_odds = self._run([espn_event], [te_duplicate])
        self.assertEqual([row[0] for row in saved_rows], ["c1"])
        # Линия TE не сохраняется для дубликата (чужой id события).
        self.assertEqual(saved_odds, [])

    def test_all_sources_down_keeps_it_honest(self):
        # Пустой ответ не создаёт фиктивных матчей и не ломает сбор.
        saved_rows, saved_odds = self._run([], [], sofa_error=True)
        self.assertEqual(saved_rows, [])
        self.assertEqual(saved_odds, [])

    def test_ufc_without_odds_records_waiting_note(self):
        ufc_event = {
            "id": "u1",
            "date": "2026-12-12T22:00:00Z",
            "competitions": [{
                "id": "u-fight-1",
                "date": "2026-12-12T22:00:00Z",
                "competitors": [
                    {"homeAway": "home", "order": 1,
                     "athlete": {"displayName": "Fighter A"}},
                    {"homeAway": "away", "order": 2,
                     "athlete": {"displayName": "Fighter B"}},
                ],
            }],
        }
        saved_rows = []
        with (
            patch.object(
                odds_collector, "_fetch_events", return_value=[ufc_event]
            ),
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(
                odds_collector, "save_current_matches",
                side_effect=lambda rows: saved_rows.extend(rows),
            ),
            patch.object(
                odds_collector, "save_current_odds", return_value=0
            ),
            patch.object(odds_collector, "prune_stale_data"),
        ):
            odds_collector.fetch_and_save_upcoming_odds(league="mma/ufc")
        self.assertEqual(len(saved_rows), 1)
        report = source_health.snapshot().get(source_health.UFC_ODDS)
        self.assertIsNotNone(report)
        self.assertTrue(report["ok"])
        self.assertEqual(report["note"], "ожидается публикация коэффициентов")


class UfcWithoutOddsTests(unittest.TestCase):
    """UFC: бой без линии БК показывается, статус строго ОЖИДАНИЕ."""

    def _market(self, with_odds=False):
        market = {
            "market_type": "moneyline",
            "market_line": 0.0,
            "selection": "home",
            "outcome": "Победа: Fighter A",
            "model_prob": 0.62,
            "raw_model_prob": 0.62,
            "market_prob": None,
            "push_prob": 0.0,
            "bookmaker": "espn",
            "last_updated_at": datetime.now(timezone.utc),
        }
        if with_odds:
            market["odds"] = 1.75
            market["market_prob"] = 0.57
            market["ev"] = 0.085
        return market

    def test_fight_without_odds_shows_model_line_and_waiting(self):
        advice = predictor.build_main_advice(
            [self._market()],
            sport="ufc",
            home_team="Fighter A",
            away_team="Fighter B",
            strategy_mode="balanced",
            deposit=10000.0,
            market_status="ok",
        )
        self.assertTrue(advice["is_model_line"])
        self.assertIsNone(advice["ev"])
        self.assertEqual(advice["stake_fraction"], 0.0)
        self.assertEqual(advice["status"], "ОЖИДАНИЕ")

    def test_fight_with_odds_can_become_value(self):
        advice = predictor.build_main_advice(
            [self._market(with_odds=True)],
            sport="ufc",
            home_team="Fighter A",
            away_team="Fighter B",
            strategy_mode="balanced",
            deposit=10000.0,
            market_status="ok",
            reliability_loader=lambda *_: {
                "sample_count": 120,
                "brier": 0.19,
                "ece": 0.03,
                "calibration_status": "активный stacking",
                "uncertainty": None,
                "uncertainty_pp": 3.0,
            },
        )
        self.assertFalse(advice["is_model_line"])
        self.assertEqual(advice["status"], "VALUE")

    def test_empty_odds_response_keeps_saved_fight(self):
        with _temp_database():
            rows = [(
                "u-fight-1", "ufc", "UFC", datetime.now(timezone.utc)
                + timedelta(days=3),
                "Fighter A", "Fighter B", "15-2", "10-3",
                datetime.now(timezone.utc),
            )]
            import database

            database.save_current_matches(rows)
            # Пустой ответ коэффициентов — не удаляет бой.
            database.save_current_odds([])
            matches = database.get_upcoming_matches(sport="ufc")
            self.assertEqual(len(matches), 1)
            # Появление линии после повторного обновления — пересчёт.
            odds_rows = [(
                "u-fight-1", "ufc", datetime.now(timezone.utc)
                + timedelta(days=3),
                "Fighter A", "Fighter B", "espn", "ESPN",
                "moneyline", 0.0, "home", 1.75,
                datetime.now(timezone.utc), "UFC",
            )]
            database.save_current_odds(odds_rows)
            quotes = database.get_upcoming_odds("ufc")
            self.assertEqual(len(quotes), 1)
            self.assertAlmostEqual(quotes[0]["odds"], 1.75)


class RefreshSpeedTests(unittest.TestCase):
    """Ускорение шага 1: теннисный проб ESPN, память 403, прогресс."""

    REFRESHED = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)

    def setUp(self):
        odds_collector.reset_sofa_session_state()

    def tearDown(self):
        odds_collector.reset_sofa_session_state()

    def test_tennis_espn_probe_span(self):
        # ESPN-теннис: 2 проверочных запроса (сегодня/завтра) вместо
        # 31 посуточного; остальные лиги — прежнее окно.
        self.assertEqual(
            odds_collector._espn_request_span("tennis/atp", 14), 2
        )
        self.assertEqual(
            odds_collector._espn_request_span("tennis/wta", 31), 2
        )
        self.assertEqual(
            odds_collector._espn_request_span("soccer/eng.1", 14), 15
        )
        self.assertEqual(odds_collector._espn_request_span("mma/ufc", 14), 15)

    def test_estimate_counts_probe_not_sweep(self):
        # 17 не-теннисных лиг × 15 дней + 2 теннисных проба × 2.
        self.assertEqual(
            odds_collector.estimate_upcoming_odds_requests(),
            17 * 15 + 2 * 2,
        )

    def test_pipeline_uses_two_day_tennis_probe(self):
        calls = []

        def fake_fetch(league_code, event_date, session=None,
                       end_date=None, failed_days=None):
            calls.append((league_code, event_date, end_date))
            return []

        with (
            patch.object(odds_collector, "_fetch_events",
                         side_effect=fake_fetch),
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(odds_collector, "save_current_matches",
                         return_value=0),
            patch.object(odds_collector, "save_current_odds", return_value=0),
            patch.object(odds_collector, "prune_stale_data"),
            patch.object(
                odds_collector, "fetch_sofa_tennis_events", return_value=[]
            ),
            patch.object(
                odds_collector.tennis_provider,
                "fetch_tennis_explorer_matches",
                return_value=[],
            ),
        ):
            odds_collector.fetch_and_save_upcoming_odds(league="tennis/atp")

        self.assertEqual(len(calls), 1)
        league_code, start, end = calls[0]
        self.assertEqual(league_code, "tennis/atp")
        self.assertEqual((end - start).days, 1)

    def test_sofa_block_remembered_for_session(self):
        import requests

        session = Mock()
        session.get.side_effect = requests.RequestException("blocked")
        with patch.object(
            odds_collector.requests, "Session", return_value=session
        ):
            first = odds_collector.fetch_sofa_tennis_events(
                refreshed_at=self.REFRESHED
            )
            self.assertEqual(first, [])
            # 2 дня × 2 хоста, дальше ранний стоп.
            self.assertEqual(session.get.call_count, 4)
            # Повторный вызов в той же сессии — без HTTP-запросов.
            second = odds_collector.fetch_sofa_tennis_events(
                refreshed_at=self.REFRESHED
            )
            self.assertEqual(second, [])
            self.assertEqual(session.get.call_count, 4)

    def test_sofa_success_clears_block_flag(self):
        # Имитация: блокировка уже запомнена.
        odds_collector._sofa_blocked_session = True
        self.assertEqual(
            odds_collector.fetch_sofa_tennis_events(
                refreshed_at=self.REFRESHED
            ),
            [],
        )
        # Реальная проверка: флаг сбрасывается при days_fetched > 0.
        good_response = Mock(status_code=200)
        good_response.raise_for_status.return_value = None
        good_response.json.return_value = {
            "events": [{"id": 5, "tournament": {
                "category": {"name": "ATP"}, "name": "X",
            }, "timestamp": (self.REFRESHED + timedelta(hours=24))
                .strftime("%Y-%m-%dT%H:%M:%S+00:00")}]
        }
        session = Mock()
        session.get.return_value = good_response
        odds_collector.reset_sofa_session_state()
        with patch.object(
            odds_collector.requests, "Session", return_value=session
        ):
            events = odds_collector.fetch_sofa_tennis_events(
                days_ahead=1, refreshed_at=self.REFRESHED
            )
        self.assertEqual([event["id"] for event in events], [5])
        self.assertFalse(odds_collector._sofa_blocked_session)

    def test_progress_callback_reports_league_and_tennis_stages(self):
        texts = []
        espn_event = {
            "id": "e1",
            "date": "2026-12-16T14:00:00Z",
            "competitions": [{
                "id": "c1",
                "date": "2026-12-16T14:00:00Z",
                "competitors": [
                    {"homeAway": "home", "order": 1,
                     "athlete": {"displayName": "A"}},
                    {"homeAway": "away", "order": 2,
                     "athlete": {"displayName": "B"}},
                ],
            }],
        }
        with (
            patch.object(odds_collector, "_fetch_events",
                         return_value=[espn_event]),
            patch.object(
                odds_collector.requests, "Session", return_value=Mock()
            ),
            patch.object(odds_collector, "save_current_matches",
                         return_value=1),
            patch.object(odds_collector, "save_current_odds", return_value=0),
            patch.object(odds_collector, "prune_stale_data"),
            patch.object(
                odds_collector, "fetch_sofa_tennis_events", return_value=[]
            ),
            patch.object(
                odds_collector.tennis_provider,
                "fetch_tennis_explorer_matches",
                return_value=[{
                    "external_event_id": "te-1",
                    "league": "ATP",
                    "tournament": "X",
                    "match_date": self.REFRESHED + timedelta(hours=20),
                    "home_team": "C D.",
                    "away_team": "E F.",
                    "odds_home": 2.0,
                    "odds_away": 1.8,
                }],
            ),
        ):
            odds_collector.fetch_and_save_upcoming_odds(
                league="tennis/atp", progress_callback=texts.append
            )
        self.assertTrue(
            any("Tennis Explorer" in text for text in texts),
            texts,
        )
        self.assertTrue(
            any("ATP (1/1)" in text for text in texts),
            texts,
        )


class SourceHealthDiagnosticsTests(unittest.TestCase):
    """Расширенные поля диагностики источников."""

    def setUp(self):
        source_health.reset()

    def tearDown(self):
        source_health.reset()

    def test_counters_accumulate_and_note_stored(self):
        source_health.record(
            source_health.TENNIS_EXPLORER, True,
            http_status=200, events_fetched=73,
            note=None,
        )
        source_health.record(
            source_health.TENNIS_EXPLORER, False,
            http_status=403,
            note="HTTP 403",
        )
        report = source_health.snapshot()[source_health.TENNIS_EXPLORER]
        self.assertFalse(report["ok"])
        self.assertEqual(report["http_status"], 403)
        self.assertEqual(report["events_fetched"], 73)
        self.assertEqual(report["note"], "HTTP 403")
        self.assertIsNotNone(report["last_success"])
        self.assertIsNotNone(report["last_attempt"])

    def test_never_ok_on_http_error(self):
        source_health.record(
            source_health.SOFASCORE, False,
            http_status=403, note="доступ заблокирован",
        )
        report = source_health.snapshot()[source_health.SOFASCORE]
        self.assertFalse(report["ok"])
        self.assertEqual(report["http_status"], 403)
        self.assertIsNone(report["last_success"])

    def test_snapshot_is_a_copy(self):
        source_health.record(source_health.ESPN, True)
        snap = source_health.snapshot()
        snap[source_health.ESPN]["ok"] = False
        self.assertTrue(
            source_health.snapshot()[source_health.ESPN]["ok"]
        )

    def test_titles_cover_all_active_sources(self):
        keys = {key for _name, key in source_health.SOURCE_TITLES}
        for key in (
            source_health.ESPN,
            source_health.ESPN_TENNIS,
            source_health.TENNIS_EXPLORER,
            source_health.SOFASCORE,
            source_health.UFC_ODDS,
            source_health.DATABASE,
        ):
            self.assertIn(key, keys)


if __name__ == "__main__":
    unittest.main()
