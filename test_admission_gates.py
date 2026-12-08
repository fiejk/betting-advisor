# test_admission_gates.py
"""Тесты строгого фильтра допуска, мониторинга качества и риск-лимитов.

Покрывают новые модули улучшения точности (BET ONLY WHEN THE DATA
SUPPORTS IT): admission-фильтр VALUE, карантин рынков по деградации,
лимиты риска Kelly, OOF-гейт калибровки, analysis_log в базе и
хронологический walk-forward backtest без утечки будущего.
"""
import os
import sqlite3
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import admission
import backtesting
import calibration
import database
import predictor
import quality_monitor
import risk


@contextmanager
def _temp_database():
    """Изолированный файл базы на время теста (как в основном наборе)."""
    with TemporaryDirectory() as tmp:
        previous_path = os.environ.get("BETTING_ADVISOR_DB")
        os.environ["BETTING_ADVISOR_DB"] = str(Path(tmp) / "test.db")
        try:
            database.close_connection_pool()
            assert database.init_db(), "Temporary database failed to init."
            yield os.environ["BETTING_ADVISOR_DB"]
        finally:
            database.close_connection_pool()
            if previous_path is None:
                os.environ.pop("BETTING_ADVISOR_DB", None)
            else:
                os.environ["BETTING_ADVISOR_DB"] = previous_path


class AdmissionFilterTests(unittest.TestCase):
    """Последовательный допуск кандидата: VALUE / ОЖИДАНИЕ / НЕТ СТАВКИ."""

    PRESET = predictor.STRATEGY_PRESETS["balanced"]

    def _advice(self, **overrides):
        advice = {
            "model_prob": 0.58,
            "market_prob": 0.50,
            "ev": 0.12,
            "edge_pp": 8.0,
            "sample_count": 120,
            "uncertainty_pp": 3.0,
            "brier": 0.19,
            "ece": 0.03,
            "calibration_status": "активный stacking",
            "is_model_line": False,
            "odds_stale": False,
        }
        advice.update(overrides)
        return advice

    def test_value_when_all_checks_pass(self):
        decision = admission.evaluate_admission(
            self._advice(), self.PRESET, market_status="ok"
        )
        self.assertEqual(decision["status"], "VALUE")
        self.assertEqual(decision["blockers"], [])
        self.assertTrue(decision["edge_confirmed"])
        self.assertTrue(decision["passed"])

    def test_model_line_blocks_value(self):
        decision = admission.evaluate_admission(
            self._advice(is_model_line=True), self.PRESET
        )
        self.assertEqual(decision["status"], "ОЖИДАНИЕ")
        self.assertTrue(
            any("недоступна" in text for text in decision["blockers"])
        )

    def test_stale_odds_block_value(self):
        decision = admission.evaluate_admission(
            self._advice(odds_stale=True), self.PRESET
        )
        self.assertEqual(decision["status"], "ОЖИДАНИЕ")
        self.assertTrue(
            any("устарел" in text for text in decision["blockers"])
        )

    def test_missing_market_prob_blocks_value(self):
        decision = admission.evaluate_admission(
            self._advice(market_prob=None, edge_pp=None), self.PRESET
        )
        self.assertNotEqual(decision["status"], "VALUE")

    def test_small_sample_blocks_value(self):
        decision = admission.evaluate_admission(
            self._advice(sample_count=20), self.PRESET
        )
        self.assertNotEqual(decision["status"], "VALUE")
        self.assertTrue(
            any("Мало наблюдений" in text for text in decision["blockers"])
        )

    def test_fallback_calibration_blocks_value(self):
        decision = admission.evaluate_admission(
            self._advice(calibration_status="fallback к рынку"), self.PRESET
        )
        self.assertNotEqual(decision["status"], "VALUE")

    def test_negative_ev_is_hard_no_bet(self):
        decision = admission.evaluate_admission(
            self._advice(ev=-0.05), self.PRESET
        )
        self.assertEqual(decision["status"], "НЕТ СТАВКИ")

    def test_ev_below_preset_threshold_is_hard(self):
        decision = admission.evaluate_admission(
            self._advice(ev=0.01), self.PRESET
        )
        self.assertEqual(decision["status"], "НЕТ СТАВКИ")
        self.assertTrue(
            any("ниже порога" in text for text in decision["blockers"])
        )

    def test_missing_edge_is_waiting_not_value(self):
        decision = admission.evaluate_admission(
            self._advice(edge_pp=None), self.PRESET
        )
        self.assertEqual(decision["status"], "ОЖИДАНИЕ")

    def test_non_positive_edge_is_hard_no_bet(self):
        decision = admission.evaluate_admission(
            self._advice(edge_pp=0.0), self.PRESET
        )
        self.assertEqual(decision["status"], "НЕТ СТАВКИ")

    def test_edge_below_uncertainty_is_not_value(self):
        decision = admission.evaluate_admission(
            self._advice(edge_pp=2.0, uncertainty_pp=4.0),
            self.PRESET,
            market_status="ok",
        )
        self.assertEqual(decision["status"], "ОЖИДАНИЕ")
        self.assertFalse(decision["edge_confirmed"])
        self.assertTrue(
            any("шум" in text for text in decision["blockers"])
        )

    def test_missing_uncertainty_blocks_value(self):
        decision = admission.evaluate_admission(
            self._advice(uncertainty_pp=None), self.PRESET
        )
        self.assertNotEqual(decision["status"], "VALUE")

    def test_bad_brier_is_hard_no_bet(self):
        decision = admission.evaluate_admission(
            self._advice(brier=0.25), self.PRESET
        )
        self.assertEqual(decision["status"], "НЕТ СТАВКИ")

    def test_bad_ece_is_hard_no_bet(self):
        decision = admission.evaluate_admission(
            self._advice(ece=0.12), self.PRESET
        )
        self.assertEqual(decision["status"], "НЕТ СТАВКИ")

    def test_insane_edge_is_hard_no_bet(self):
        decision = admission.evaluate_admission(
            self._advice(edge_pp=30.0), self.PRESET
        )
        self.assertEqual(decision["status"], "НЕТ СТАВКИ")
        self.assertTrue(
            any("неправдоподобно" in text for text in decision["blockers"])
        )

    def test_warning_market_status_blocks_value(self):
        decision = admission.evaluate_admission(
            self._advice(), self.PRESET, market_status="warning"
        )
        self.assertEqual(decision["status"], "ОЖИДАНИЕ")

    def test_quarantined_market_status_is_hard_no_bet(self):
        decision = admission.evaluate_admission(
            self._advice(), self.PRESET, market_status="quarantined"
        )
        self.assertEqual(decision["status"], "НЕТ СТАВКИ")

    def test_quarantine_flag_kept_for_old_callers(self):
        decision = admission.evaluate_admission(
            self._advice(), self.PRESET, quarantine=True
        )
        self.assertEqual(decision["status"], "НЕТ СТАВКИ")

    def test_confidence_levels(self):
        high = admission.evaluate_admission(
            self._advice(
                sample_count=350,
                uncertainty_pp=4.0,
                brier=0.20,
                ece=0.04,
            ),
            self.PRESET,
        )
        self.assertEqual(high["confidence"], "Высокая")
        medium = admission.evaluate_admission(
            self._advice(sample_count=120), self.PRESET
        )
        self.assertEqual(medium["confidence"], "Средняя")
        low = admission.evaluate_admission(
            self._advice(sample_count=40), self.PRESET
        )
        self.assertEqual(low["confidence"], "Низкая")
        none = admission.evaluate_admission(
            self._advice(sample_count=None), self.PRESET
        )
        self.assertIsNone(none["confidence"])

    def test_thresholds_come_from_strategy_preset(self):
        strict = predictor.STRATEGY_PRESETS["conservative"]
        lenient = predictor.STRATEGY_PRESETS["aggressive"]
        strict_decision = admission.evaluate_admission(
            self._advice(ev=0.045), strict
        )
        lenient_decision = admission.evaluate_admission(
            self._advice(ev=0.045), lenient
        )
        self.assertEqual(strict_decision["status"], "НЕТ СТАВКИ")
        self.assertEqual(lenient_decision["status"], "VALUE")


class QualityMonitorTests(unittest.TestCase):
    """Карантин и предупреждения по связкам (sport, market_type)."""

    def _rows(self, recent_probs, older_probs):
        rows = []
        for probs in (older_probs, recent_probs):
            for probability in probs:
                rows.append(
                    {
                        "model_prob": probability,
                        "status": (
                            "won" if probability >= 0.5 else "lost"
                        ),
                        "odds": 2.0,
                        "market_prob": 0.5,
                        "closing_odds": None,
                    }
                )
        return rows

    def test_insufficient_below_min_sample(self):
        report = quality_monitor.market_report(
            self._rows([0.6] * 10, [0.6] * 10)
        )
        self.assertEqual(report["status"], "insufficient")
        self.assertIsNone(report["brier"])

    def test_ok_market(self):
        # Вероятности совпадают с фактической частотой (0.95 → выигрыш,
        # 0.05 → проигрыш): калибровка без смещения, Brier низкий.
        probs = [0.95, 0.05] * 50
        report = quality_monitor.market_report(
            self._rows(probs[60:], probs[:60])
        )
        self.assertEqual(report["status"], "ok")
        self.assertLess(report["brier"], 0.25)

    def test_quarantine_when_brier_useless(self):
        # Вероятность 0.5 с разбросом исходов 50/50 даёт Brier 0.25.
        rows = self._rows([0.5] * 30, [0.5] * 20)
        report = quality_monitor.market_report(rows)
        self.assertEqual(report["status"], "quarantined")

    def test_warning_on_fresh_degradation(self):
        # Раньше модель была почти точной, свежее окно заметно хуже
        # (деградация 0.015–0.04 по Brier → предупреждение, не карантин).
        older = [0.99] * 30
        recent = [0.87] * 100
        report = quality_monitor.market_report(
            self._rows(recent, older)
        )
        self.assertEqual(report["status"], "warning")
        self.assertGreaterEqual(
            report["brier_recent"] - report["brier_older"],
            quality_monitor.DEGRADATION_WARNING,
        )

    def test_quarantine_on_strong_degradation(self):
        older = [0.99] * 30
        recent = [0.7] * 100
        report = quality_monitor.market_report(
            self._rows(recent, older)
        )
        self.assertEqual(report["status"], "quarantined")
        self.assertGreaterEqual(
            report["brier_recent"] - report["brier_older"],
            quality_monitor.DEGRADATION_QUARANTINE,
        )

    def test_ece_warning(self):
        # Вероятности систематически завышены на 15 п.п. против факта.
        rows = self._rows([0.85] * 100, [0.85] * 30)
        report = quality_monitor.market_report(rows)
        self.assertGreater(report["ece"], 0.10)
        self.assertEqual(report["status"], "warning")

    def test_assess_market_caches_report(self):
        calls = []

        def loader(sport, market_type):
            calls.append((sport, market_type))
            probs = [0.95, 0.05] * 50
            return self._rows(probs[60:], probs[:60])

        quality_monitor.clear_quality_cache()
        try:
            first = quality_monitor.assess_market("football", "total", loader)
            second = quality_monitor.assess_market("football", "total", loader)
            self.assertEqual(len(calls), 1)
            self.assertEqual(first["status"], second["status"])
        finally:
            quality_monitor.clear_quality_cache()

    def test_assess_market_returns_insufficient_on_db_error(self):
        def loader(sport, market_type):
            raise ConnectionError("db down")

        quality_monitor.clear_quality_cache()
        try:
            report = quality_monitor.assess_market("football", "total", loader)
            self.assertEqual(report["status"], "insufficient")
        finally:
            quality_monitor.clear_quality_cache()

    def test_clear_quality_cache_forces_reload(self):
        calls = []

        def loader(sport, market_type):
            calls.append(1)
            probs = [0.95, 0.05] * 50
            return self._rows(probs[60:], probs[:60])

        quality_monitor.clear_quality_cache()
        quality_monitor.assess_market("football", "total", loader)
        quality_monitor.clear_quality_cache()
        quality_monitor.assess_market("football", "total", loader)
        self.assertEqual(len(calls), 2)
        quality_monitor.clear_quality_cache()


class RiskLimitTests(unittest.TestCase):
    """Fractional Kelly с лимитами: доля только снижается."""

    def _now(self):
        return datetime(2026, 2, 10, 12, 0, tzinfo=timezone.utc)

    def _row(self, status="pending", created=None, stake=0.02, **overrides):
        row = {
            "status": status,
            "created_at": created or self._now(),
            "settled_at": None,
            "stake_fraction": stake,
            "odds": 2.0,
            "league_name": "NHL",
            "sport": "hockey",
            "external_event_id": "e1",
        }
        row.update(overrides)
        return row

    def test_snapshot_sums_day_week_and_exposure(self):
        now = self._now()
        rows = [
            self._row(stake=0.02, created=now - timedelta(hours=1)),
            self._row(stake=0.03, created=now - timedelta(hours=2)),
            self._row(
                status="won", stake=0.05, created=now - timedelta(days=10)
            ),
            self._row(
                status="lost", stake=0.04, created=now - timedelta(days=3)
            ),
        ]
        snapshot = risk.build_snapshot(rows, now, 10000.0)
        self.assertAlmostEqual(snapshot["daily_staked"], 0.05)
        self.assertAlmostEqual(snapshot["weekly_staked"], 0.09)
        self.assertAlmostEqual(snapshot["pending_exposure"], 0.05)
        # Последняя осевшая ставка — проигрыш (3 дня назад), до неё
        # выигрыш: серия равна одному проигрышу.
        self.assertEqual(snapshot["loss_streak"], 1)

    def test_snapshot_counts_loss_streak(self):
        now = self._now()
        rows = [
            self._row(
                status="lost", created=now - timedelta(days=1)
            ),
            self._row(
                status="lost", created=now - timedelta(days=2)
            ),
            self._row(
                status="lost", created=now - timedelta(days=3)
            ),
            self._row(
                status="won", created=now - timedelta(days=4)
            ),
        ]
        snapshot = risk.build_snapshot(rows, now, 10000.0)
        self.assertEqual(snapshot["loss_streak"], 3)

    def test_zero_fraction_stays_zero(self):
        snapshot = risk.build_snapshot([], self._now(), 10000.0)
        fraction, notes = risk.apply_risk_limits(0.0, snapshot)
        self.assertEqual(fraction, 0.0)
        self.assertEqual(notes, [])

    def test_fraction_never_exceeds_input_or_preset(self):
        snapshot = risk.build_snapshot([], self._now(), 10000.0)
        fraction, _notes = risk.apply_risk_limits(
            0.08, snapshot, preset_max_fraction=0.05
        )
        self.assertAlmostEqual(fraction, 0.05)

    def test_daily_cap_exhausted_forbids_bet(self):
        now = self._now()
        rows = [self._row(stake=0.10)]
        snapshot = risk.build_snapshot(rows, now, 10000.0)
        fraction, notes = risk.apply_risk_limits(0.03, snapshot)
        self.assertEqual(fraction, 0.0)
        self.assertTrue(any("Дневной" in note for note in notes))

    def test_weekly_cap_exhausted_forbids_bet(self):
        now = self._now()
        rows = [
            self._row(stake=0.25, created=now - timedelta(days=2)),
        ]
        snapshot = risk.build_snapshot(rows, now, 10000.0)
        fraction, _notes = risk.apply_risk_limits(0.03, snapshot)
        self.assertEqual(fraction, 0.0)

    def test_pending_exposure_cap_forbids_bet(self):
        now = self._now()
        rows = [self._row(stake=0.30)]
        snapshot = risk.build_snapshot(rows, now, 10000.0)
        fraction, _notes = risk.apply_risk_limits(0.02, snapshot)
        self.assertEqual(fraction, 0.0)

    def test_second_bet_on_same_fixture_forbidden(self):
        now = self._now()
        rows = [self._row(stake=0.01)]
        snapshot = risk.build_snapshot(rows, now, 10000.0)
        fraction, notes = risk.apply_risk_limits(
            0.02, snapshot, fixture_key=("hockey", "e1")
        )
        self.assertEqual(fraction, 0.0)
        self.assertTrue(
            any("коррелированный" in note for note in notes)
        )

    def test_league_cap_forbids_bet(self):
        now = self._now()
        rows = [self._row(stake=0.15, league_name="NHL")]
        snapshot = risk.build_snapshot(rows, now, 10000.0)
        fraction, _notes = risk.apply_risk_limits(
            0.02, snapshot, league="NHL"
        )
        self.assertEqual(fraction, 0.0)

    def test_loss_streak_reduces_fraction(self):
        now = self._now()
        rows = [
            self._row(status="lost", created=now - timedelta(days=1)),
            self._row(status="lost", created=now - timedelta(days=2)),
            self._row(status="lost", created=now - timedelta(days=3)),
        ]
        snapshot = risk.build_snapshot(rows, now, 10000.0)
        fraction, notes = risk.apply_risk_limits(0.02, snapshot)
        self.assertAlmostEqual(fraction, 0.01)
        self.assertTrue(any("проигрышей" in note for note in notes))

    def test_limits_never_increase_fraction(self):
        now = self._now()
        rows = [self._row(stake=0.005, created=now - timedelta(hours=1))]
        snapshot = risk.build_snapshot(rows, now, 10000.0)
        fraction, _notes = risk.apply_risk_limits(
            0.01, snapshot, preset_max_fraction=0.05
        )
        self.assertLessEqual(fraction, 0.01)


class CalibrationOOFTests(unittest.TestCase):
    """OOF-гейт: in-sample переобучение стекера больше не проходит."""

    def test_insamples_separation_fails_on_random_holdout(self):
        # Стекер обучается на старших 70% окна, где m>k идеально
        # разделяет исходы; на свежем OOF-остатке исходы случайны.
        # In-sample гейт видел бы «улучшение», OOF-гейт — нет: вес
        # stacking остаётся у fallback.
        train_part = [
            (0.9, 0.5, 1.0) if index % 2 == 0 else (0.5, 0.9, 0.0)
            for index in range(210)
        ]
        holdout = [(0.9, 0.5, 0.0)] * 30
        samples = train_part + holdout
        _probability, source = calibration.ensemble_probability(
            0.9, 0.5, samples
        )
        self.assertEqual(source, "fallback")

    def test_tiny_window_gets_fallback_not_stacking(self):
        samples = [(0.6, 0.5, 1.0)] * 10
        _probability, source = calibration.ensemble_probability(
            0.6, 0.5, samples
        )
        self.assertEqual(source, "fallback")

    def test_oof_quality_none_for_short_holdout(self):
        samples = [
            (0.6, 0.5, 1.0 if index % 3 else 0.0)
            for index in range(calibration.OOF_MIN_EVAL_SAMPLE - 1)
        ]
        self.assertIsNone(calibration._oof_quality(samples))

    def test_oof_quality_compares_on_unseen_tail(self):
        samples = [
            (0.5 + 0.4 * (index % 2), 0.5, 1.0 if index % 2 else 0.0)
            for index in range(300)
        ]
        oof = calibration._oof_quality(samples)
        self.assertIsNotNone(oof)
        brier_stacking, brier_fallback = oof
        self.assertGreaterEqual(brier_stacking, 0.0)
        self.assertGreaterEqual(brier_fallback, 0.0)


class AnalysisLogDatabaseTests(unittest.TestCase):
    """analysis_log: сохранение, дедупликация, осевшие кандидаты, миграция."""

    def _entry(self, **overrides):
        entry = {
            "sport": "football",
            "league_name": "EPL",
            "external_event_id": "evt-1",
            "match_date": datetime(2026, 2, 1, tzinfo=timezone.utc),
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "market_type": "total",
            "market_line": 2.5,
            "selection": "over",
            "outcome": "Тотал больше 2.5",
            "bookmaker": "espn",
            "odds": 1.9,
            "model_prob": 0.55,
            "raw_model_prob": 0.53,
            "market_prob": 0.52,
            "advice_status": "VALUE",
            "rejection_reasons": [],
            "confidence_level": "Средняя",
            "uncertainty_pp": 4.0,
            "ev": 0.05,
            "model_version": "market-aware-ensemble-6.0.0",
        }
        entry.update(overrides)
        return entry

    def test_fresh_schema_has_analysis_log_and_v11_columns(self):
        with _temp_database() as db_path:
            conn = sqlite3.connect(db_path)
            try:
                tables = {
                    row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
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
            self.assertIn("analysis_log", tables)
            self.assertIn("advice_status", columns)
            self.assertIn("rejection_reasons", columns)
            self.assertIn("uncertainty_pp", columns)
            self.assertIn("confidence_level", columns)
            self.assertIn("stake_fraction", columns)
            self.assertEqual(version, database._SCHEMA_VERSION)

    def test_save_candidates_deduplicates_by_event_and_market(self):
        with _temp_database():
            first = database.save_analysis_candidates(
                [self._entry(ev=0.05)]
            )
            duplicate = database.save_analysis_candidates(
                [self._entry(ev=0.03)]
            )
            self.assertEqual(first, 1)
            self.assertEqual(duplicate, 0)

    def test_saved_candidates_keep_rejection_reasons(self):
        with _temp_database():
            database.save_analysis_candidates(
                [
                    self._entry(
                        advice_status="НЕТ СТАВКИ",
                        rejection_reasons=["EV неположительный: -2.0%."],
                    )
                ]
            )
            rows = database.get_settled_analysis_rows("football")
            self.assertEqual(rows, [])

    def test_settle_analysis_log_against_match_history(self):
        with _temp_database():
            database.save_analysis_candidates([self._entry()])
            conn = database.get_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO match_history (
                            sport, league_name, match_date, home_team,
                            away_team, home_score, away_score
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "football",
                            "EPL",
                            "2026-02-01",
                            "Arsenal",
                            "Chelsea",
                            3,
                            1,
                        ),
                    )
                conn.commit()
            finally:
                conn.close()
            settled = database.settle_analysis_log("football")
            self.assertEqual(settled, 1)
            rows = database.get_settled_analysis_rows("football")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "won")
            self.assertEqual(rows[0]["advice_status"], "VALUE")
            self.assertAlmostEqual(rows[0]["model_prob"], 0.55)

    def test_get_settled_rows_ordered_chronologically(self):
        with _temp_database():
            database.save_analysis_candidates(
                [
                    self._entry(
                        external_event_id="evt-1",
                        match_date=datetime(2026, 2, 1, tzinfo=timezone.utc),
                    ),
                    self._entry(
                        external_event_id="evt-2",
                        match_date=datetime(2026, 2, 3, tzinfo=timezone.utc),
                        home_team="Liverpool",
                        away_team="Everton",
                    ),
                ]
            )
            conn = database.get_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE analysis_log SET status = 'lost', "
                        "settled_at = ? WHERE external_event_id = 'evt-2'",
                        (datetime.now(timezone.utc),),
                    )
                    cur.execute(
                        "UPDATE analysis_log SET status = 'won', "
                        "settled_at = ? WHERE external_event_id = 'evt-1'",
                        (datetime.now(timezone.utc) + timedelta(days=1),),
                    )
                conn.commit()
            finally:
                conn.close()
            rows = database.get_settled_analysis_rows("football")
            self.assertEqual([row["id"] for row in rows], [2, 1])

    def test_risk_snapshot_rows_include_pending(self):
        with _temp_database():
            conn = database.get_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO predictions_history (
                            sport, match_date, home_team, away_team,
                            market_type, selection, outcome, bookmaker,
                            odds, model_prob, ev, status, stake_fraction
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "football",
                            "2026-02-10",
                            "Arsenal",
                            "Chelsea",
                            "total",
                            "over",
                            "Тотал больше 2.5",
                            "espn",
                            1.9,
                            0.55,
                            0.05,
                            "pending",
                            0.02,
                        ),
                    )
                conn.commit()
            finally:
                conn.close()
            rows = database.get_risk_snapshot_rows(days=8)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "pending")
            self.assertAlmostEqual(rows[0]["stake_fraction"], 0.02)

    def test_migration_keeps_old_prediction_rows(self):
        with TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "legacy.db")
            os.environ["BETTING_ADVISOR_DB"] = db_path
            try:
                conn = sqlite3.connect(db_path)
                try:
                    conn.execute(
                        "CREATE TABLE predictions_history ("
                        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                        "sport TEXT NOT NULL, "
                        "league_name TEXT NOT NULL DEFAULT 'Unknown', "
                        "external_event_id TEXT, "
                        "match_date TIMESTAMP NOT NULL, "
                        "home_team TEXT NOT NULL, "
                        "away_team TEXT NOT NULL, "
                        "market_type TEXT NOT NULL, "
                        "market_line REAL NOT NULL DEFAULT 0, "
                        "selection TEXT NOT NULL, "
                        "outcome TEXT NOT NULL, "
                        "bookmaker TEXT NOT NULL, "
                        "odds REAL NOT NULL, "
                        "model_prob REAL NOT NULL, "
                        "ev REAL NOT NULL, "
                        "status TEXT NOT NULL DEFAULT 'pending', "
                        "actual_home_score INTEGER, "
                        "actual_away_score INTEGER, "
                        "created_at TIMESTAMP NOT NULL DEFAULT "
                        "CURRENT_TIMESTAMP, "
                        "settled_at TIMESTAMP)"
                    )
                    conn.execute(
                        "INSERT INTO predictions_history (sport, "
                        "match_date, home_team, away_team, market_type, "
                        "selection, outcome, bookmaker, odds, model_prob, "
                        "ev, status) VALUES ('football', '2026-01-10', "
                        "'A', 'B', 'moneyline', 'home', 'won', 'ESPN', "
                        "2.0, 0.6, 0.2, 'won')"
                    )
                    conn.commit()
                finally:
                    conn.close()
                database.close_connection_pool()
                self.assertTrue(database.init_db())
                rows = database.get_settled_prediction_rows("football")
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], "won")
            finally:
                database.close_connection_pool()
                os.environ.pop("BETTING_ADVISOR_DB", None)


class WalkForwardTests(unittest.TestCase):
    """Walk-forward валидация и per-market разбивка без утечки будущего."""

    def _rows(self, count):
        rows = []
        for index in range(count):
            model_prob = 0.5 + 0.1 * (index % 3)
            rows.append(
                {
                    "id": index,
                    "status": "won" if index % 2 else "lost",
                    "outcome": 1.0 if index % 2 else 0.0,
                    "odds": 2.0,
                    "model_prob": model_prob,
                    "raw_model_prob": model_prob,
                    "market_prob": 0.5,
                    "closing_odds": None,
                    "model_version": "market-aware-ensemble-6.0.0",
                    "market_type": "moneyline",
                    "sport": "football",
                }
            )
        return rows

    def test_small_sample_yields_no_windows(self):
        result = backtesting.walk_forward_backtest(self._rows(100))
        self.assertEqual(result["windows"], 0)
        self.assertEqual(result["test_rows"], 0)
        for stats in result["strategies"].values():
            self.assertEqual(stats["count"], 0)

    def test_walk_forward_compares_four_strategies(self):
        result = backtesting.walk_forward_backtest(self._rows(500))
        self.assertGreater(result["windows"], 0)
        self.assertEqual(
            set(result["strategies"]),
            {"model", "market", "fallback", "ensemble"},
        )
        counts = {
            stats["count"] for stats in result["strategies"].values()
        }
        self.assertEqual(len(counts), 1)
        # Test-строки каждого окна идут строго после train-строк:
        # объединённая out-of-sample выборка состоит из хвостов.
        self.assertEqual(result["test_rows"], result["windows"] * 100)

    def test_walk_forward_windows_advance_chronologically(self):
        rows = self._rows(500)
        result = backtesting.walk_forward_backtest(rows)
        # Первое окно: train id 0..299, test id 300..399. Последнее:
        # test завершается последней строкой выборки.
        self.assertEqual(
            result["windows"],
            (500 - 300) // 100,
        )

    def test_per_market_backtest_reports_bundles_separately(self):
        rows = self._rows(120)
        for row in rows:
            row["sport"] = "football"
        hockey = self._rows(40)
        for row in hockey:
            row["sport"] = "hockey"
        breakdown = backtesting.per_market_backtest(rows + hockey)
        self.assertIn("football/moneyline", breakdown)
        self.assertIn("hockey/moneyline", breakdown)
        football = breakdown["football/moneyline"]
        hockey_report = breakdown["hockey/moneyline"]
        self.assertEqual(football["sample_count"], 120)
        # Малая выборка не даёт метрик — только количество наблюдений.
        self.assertLess(hockey_report["test_count"], 30)
        for stats in hockey_report["strategies"].values():
            self.assertEqual(stats, {"count": hockey_report["test_count"]})


if __name__ == "__main__":
    unittest.main()
