# model_evaluator.py
"""Оценка качества прогнозов: Brier, Log Loss, ECE, ROI и CLV.

Модуль чистый (stdlib math) и не обращается к базе: строки осевших
прогнозов читает вызывающий код (database.get_settled_prediction_rows).

  - Brier Score и Log Loss переиспользуются из backtest_metrics;
  - ECE (Expected Calibration Error) считается по равномерным бинам
    вероятностей: Σ (n_b/N)·|mean(p_b) − mean(y_b)|;
  - ROI — реализованная прибыль flat-ставки: Σ(выигрыш) / число ставок;
  - CLV (Closing Line Value) — (closing_odds / taken_odds) − 1 по каждой
    ставке с известной закрывающей линией; положительный CLV означает,
    что ставка зашла по коэффициенту лучше закрытия рынка.
"""
import math

import backtest_metrics

ECE_BIN_COUNT = 10


def is_valid_probability(value):
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and 0.0 <= float(value) <= 1.0
    )


_valid_probability = is_valid_probability


def expected_calibration_error(probabilities, outcomes, bin_count=ECE_BIN_COUNT):
    """ECE по равномерным бинам и статистика бинов для калибровочной кривой.

    Возвращает (ece, bins), где bins — список словарей
    {lower, upper, count, mean_prob, mean_outcome} для непустых бинов.
    """
    if len(probabilities) != len(outcomes):
        raise ValueError("Длины probabilities и outcomes не совпадают.")
    if not probabilities:
        raise ValueError("Нет осевших прогнозов для расчёта ECE.")
    for probability, outcome in zip(probabilities, outcomes):
        if not _valid_probability(probability):
            raise ValueError(f"Некорректная вероятность: {probability!r}")
        if float(outcome) not in (0.0, 1.0):
            raise ValueError(f"Исход должен быть 0 или 1: {outcome!r}")

    bins = [
        {"lower": i / bin_count, "upper": (i + 1) / bin_count,
         "count": 0, "prob_sum": 0.0, "outcome_sum": 0.0}
        for i in range(bin_count)
    ]
    for probability, outcome in zip(probabilities, outcomes):
        index = min(bin_count - 1, int(float(probability) * bin_count))
        entry = bins[index]
        entry["count"] += 1
        entry["prob_sum"] += float(probability)
        entry["outcome_sum"] += float(outcome)

    filled = []
    for entry in bins:
        if entry["count"]:
            entry["mean_prob"] = entry["prob_sum"] / entry["count"]
            entry["mean_outcome"] = entry["outcome_sum"] / entry["count"]
        entry.pop("prob_sum")
        entry.pop("outcome_sum")
        if entry["count"]:
            filled.append(entry)

    total = len(probabilities)
    ece = sum(
        entry["count"] / total
        * abs(entry["mean_prob"] - entry["mean_outcome"])
        for entry in filled
    )
    return ece, filled


def closing_line_value(taken_odds, closing_odds):
    """CLV одной ставки: (closing_odds / taken_odds) − 1; None без данных."""
    if (
        isinstance(taken_odds, bool)
        or not isinstance(taken_odds, (int, float))
        or not math.isfinite(taken_odds)
        or taken_odds <= 1
        or isinstance(closing_odds, bool)
        or not isinstance(closing_odds, (int, float))
        or not math.isfinite(closing_odds)
        or closing_odds <= 1
    ):
        return None
    return float(closing_odds) / float(taken_odds) - 1.0


def mean_clv(rows):
    """Средний CLV по строкам с коэффициентом и закрывающей линией.

    Строка — словарь с ключами ``odds`` (взятый кэф) и ``closing_odds``.
    Строки без закрывающей линии пропускаются; без валидных строк — None.
    """
    values = []
    for row in rows:
        value = closing_line_value(row.get("odds"), row.get("closing_odds"))
        if value is not None:
            values.append(value)
    if not values:
        return None
    return sum(values) / len(values)


def flat_stake_roi(rows, probabilities):
    """ROI flat-ставки по отобранным строкам: Σ(прибыль) / число ставок.

    Строка — словарь со статусом ('won'/'lost'/'push') и коэффициентом
    ``odds``; probabilities — вероятности той же стратегии, задающие
    отбор ставок (ставка там, где EV = p·odds − 1 > 0). Возврат
    (roi, bet_count); без отобранных ставок — (None, 0).
    """
    if len(rows) != len(probabilities):
        raise ValueError("Длины rows и probabilities не совпадают.")
    net_profit = 0.0
    bet_count = 0
    for row, probability in zip(rows, probabilities):
        odds = row.get("odds")
        if (
            isinstance(odds, bool)
            or not isinstance(odds, (int, float))
            or not math.isfinite(odds)
            or odds <= 1
            or not _valid_probability(probability)
        ):
            continue
        if float(probability) * odds - 1.0 <= 0.0:
            continue
        status = row.get("status")
        if status == "won":
            net_profit += float(odds) - 1.0
        elif status == "lost":
            net_profit -= 1.0
        bet_count += 1
    if not bet_count:
        return None, 0
    return net_profit / bet_count, bet_count


def evaluate_probability_set(probabilities, outcomes, bin_count=ECE_BIN_COUNT):
    """Сводные метрики одного набора вероятностей (Brier, LogLoss, ECE)."""
    return {
        "brier": backtest_metrics.brier_score(probabilities, outcomes),
        "log_loss": backtest_metrics.log_loss(probabilities, outcomes),
        "ece": expected_calibration_error(
            probabilities, outcomes, bin_count
        )[0],
    }
