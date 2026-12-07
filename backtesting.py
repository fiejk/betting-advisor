# backtesting.py
"""Исторический бэктест Market-Aware Ensemble против базлайнов.

Разделение строго хронологическое, без случайного перемешивания:
первые 60% осевших прогнозов — train, следующие 20% — validation,
последние 20% — test. Будущее не может протечь в прошлое: stacking
обучается только на train, validation используется для гейта качества,
и лишь затем обе стратегии сравниваются на нетронутом test-отрезке.

Сравнение трёх стратегий на тестовом отрезке:
  1. Только модель — вероятности raw_model_prob;
  2. Только рынок — девиг-вероятность market_prob (сохранённая
     без маржи; строки без неё пропускаются);
  3. Ансамбль — Logistic Stacking, обученный на train-отрезке.
"""
import math

import backtest_metrics
import calibration
import model_evaluator

TRAIN_FRACTION = 0.6
VALIDATION_FRACTION = 0.2


def _valid_probability(value):
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and 0.0 < float(value) < 1.0
    )


def chronological_split(rows):
    """(train, validation, test) в исходном порядке строк, 60/20/20.

    Строки уже отсортированы по времени (database.get_settled_prediction_rows):
    train — самые старые, test — самые новые. Без перемешивания: никакая
    информация из test не участвует в обучении.
    """
    if not rows:
        return [], [], []
    n = len(rows)
    train_end = int(n * TRAIN_FRACTION)
    validation_end = int(n * (TRAIN_FRACTION + VALIDATION_FRACTION))
    # Границы не должны схлопываться: минимальный отрезок — 1 строка.
    train_end = min(max(train_end, 1), n - 2) if n >= 3 else 1
    validation_end = (
        min(max(validation_end, train_end + 1), n - 1)
        if n >= 3 else min(train_end, n)
    )
    return (
        list(rows[:train_end]),
        list(rows[train_end:validation_end]),
        list(rows[validation_end:]),
    )


def _extract_pairs(rows):
    """Строки с обеими вероятностями и исходом: (model, market, outcome)."""
    pairs = []
    for row in rows:
        model_prob = row.get("raw_model_prob")
        market_prob = row.get("market_prob")
        if model_prob is None:
            model_prob = row.get("model_prob")
        if not _valid_probability(model_prob) or not _valid_probability(
            market_prob
        ):
            continue
        pairs.append(
            (float(model_prob), float(market_prob), float(row["outcome"]))
        )
    return pairs


def _strategy_rows(rows, probabilities):
    """Строки и вероятности, по которым стратегия реально сравнима."""
    usable_rows = []
    usable_probs = []
    for row, probability in zip(rows, probabilities):
        if probability is None:
            continue
        usable_rows.append(row)
        usable_probs.append(probability)
    return usable_rows, usable_probs


def run_backtest(rows):
    """Сравнение трёх стратегий на хронологическом test-отрезке.

    Возвращает словарь со схемой сплита, размерами отрезков, метриками
    каждой стратегии (Brier, Log Loss, ECE, flat-ROI по value-ставкам
    EV > 0) и средним CLV тестового отрезка.
    """
    train, validation, test = chronological_split(rows)
    result = {
        "total": len(rows),
        "train_size": len(train),
        "validation_size": len(validation),
        "test_size": len(test),
        "strategies": {},
        "mean_clv": model_evaluator.mean_clv(test),
    }
    if not test:
        return result

    model_probs = [
        (
            float(row.get("raw_model_prob")
                  if row.get("raw_model_prob") is not None
                  else row["model_prob"])
            if _valid_probability(
                row.get("raw_model_prob")
                if row.get("raw_model_prob") is not None
                else row["model_prob"]
            )
            else None
        )
        for row in test
    ]
    market_probs = [
        float(row["market_prob"])
        if _valid_probability(row.get("market_prob"))
        else None
        for row in test
    ]

    model_rows, model_probs = _strategy_rows(test, model_probs)
    market_rows, market_probs = _strategy_rows(test, market_probs)

    ensemble = calibration.train_logistic_stacker(
        _extract_pairs(train)
    )
    ensemble_probs = []
    for row in test:
        model_prob = row.get("raw_model_prob")
        if model_prob is None:
            model_prob = row.get("model_prob")
        market_prob = row.get("market_prob")
        if (
            not _valid_probability(model_prob)
            or not _valid_probability(market_prob)
            or ensemble is None
        ):
            ensemble_probs.append(None)
            continue
        ensemble_probs.append(
            calibration.stacking_probability(
                ensemble, model_prob, market_prob
            )
        )
    ensemble_rows, ensemble_probs = _strategy_rows(test, ensemble_probs)

    for name, strategy_rows, probabilities in (
        ("model", model_rows, model_probs),
        ("market", market_rows, market_probs),
        ("ensemble", ensemble_rows, ensemble_probs),
    ):
        if not probabilities:
            result["strategies"][name] = {"count": 0}
            continue
        outcomes = [
            1.0 if row["status"] == "won" else 0.0
            for row in strategy_rows
        ]
        roi, bet_count = model_evaluator.flat_stake_roi(
            strategy_rows, probabilities
        )
        result["strategies"][name] = {
            "count": len(probabilities),
            **model_evaluator.evaluate_probability_set(
                probabilities, outcomes
            ),
            "roi": roi,
            "value_bets": bet_count,
        }
    return result
