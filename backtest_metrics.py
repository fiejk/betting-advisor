# backtest_metrics.py
"""Метрики калибровки прогнозов: Brier Score и Log Loss.

Функции чистые и не обращаются к базе: вызывающий код сам передаёт строки
из ``predictions_history`` (например, через ``database.get_model_accuracy_report``
или прямой SELECT по осевшим прогнозам ``status IN ('won', 'lost')``).

Для каждой осевшей ставки считаются метрики двух прогнозов:
  - модель: ``model_prob`` из снимка ``predictions_history``;
  - рынок: вероятность, снятая с линии без маржи (девиг), либо — когда
    полная линия не сохранена — «сырая» implied-вероятность 1/odds
    (завышена на размер маржи, поэтому цифры рынка консервативны).

``push`` (возврат) исключается: для бинарной метрики исход не определён.
"""
import math


def _valid_probability(value):
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and 0.0 <= float(value) <= 1.0
    )


def _valid_outcome(value):
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and float(value) in (0.0, 1.0)
    )


def brier_score(probabilities, outcomes):
    """Brier Score = среднее (p - y)^2 по осевшим ставкам (0 = идеально)."""
    if len(probabilities) != len(outcomes):
        raise ValueError("Длины probabilities и outcomes не совпадают.")
    if not probabilities:
        raise ValueError("Нет осевших прогнозов для расчёта.")
    for probability, outcome in zip(probabilities, outcomes):
        if not _valid_probability(probability):
            raise ValueError(f"Некорректная вероятность: {probability!r}")
        if not _valid_outcome(outcome):
            raise ValueError(f"Исход должен быть 0 или 1: {outcome!r}")
    return sum(
        (float(p) - float(y)) ** 2 for p, y in zip(probabilities, outcomes)
    ) / len(probabilities)


def log_loss(probabilities, outcomes, epsilon=1e-12):
    """Log Loss = -среднее (y·ln p + (1-y)·ln(1-p)); вероятности клипуются."""
    if len(probabilities) != len(outcomes):
        raise ValueError("Длины probabilities и outcomes не совпадают.")
    if not probabilities:
        raise ValueError("Нет осевших прогнозов для расчёта.")
    for probability, outcome in zip(probabilities, outcomes):
        if not _valid_probability(probability):
            raise ValueError(f"Некорректная вероятность: {probability!r}")
        if not _valid_outcome(outcome):
            raise ValueError(f"Исход должен быть 0 или 1: {outcome!r}")
    total = 0.0
    for probability, outcome in zip(probabilities, outcomes):
        p = min(max(float(probability), epsilon), 1.0 - epsilon)
        y = float(outcome)
        total += -(y * math.log(p) + (1.0 - y) * math.log(1.0 - p))
    return total / len(probabilities)


def devig(odds_rows):
    """Пропорциональный девиг: p_i = (1/o_i) / Σ(1/o_j) для полной линии.

    Приближение того же принципа, что и ``predictor._no_vig_market_probabilities``:
    годится как рыночный базлайн в бэктесте, когда полная линия известна.
    """
    if not odds_rows:
        raise ValueError("Пустая линия.")
    inverse = []
    for odds in odds_rows:
        if (
            isinstance(odds, bool)
            or not isinstance(odds, (int, float))
            or not math.isfinite(odds)
            or odds <= 1
        ):
            raise ValueError(f"Некорректный коэффициент: {odds!r}")
        inverse.append(1.0 / float(odds))
    total = sum(inverse)
    return [p / total for p in inverse]


def evaluate_prediction_rows(rows):
    """Метрики модели против рынка по осевшим прогнозам predictions_history.

    Каждый элемент ``rows`` — словарь со статусом осевшей ставки ('won' или
    'lost'), вероятностью модели ``model_prob`` и коэффициентом ``odds``.
    Если в строке есть ``market_prob`` (девиг-вероятность рынка),
    используется она; иначе рыночный базлайн — сырая implied-вероятность
    1/odds. Строки с некорректными полями пропускаются.

    Возвращает словарь с числом учтённых прогнозов и парами метрик
    (меньше — лучше калибровка).
    """
    model_probs, market_probs, outcomes = [], [], []
    for row in rows:
        try:
            status = row["status"]
            if status not in ("won", "lost"):
                continue
            model_prob = float(row["model_prob"])
            odds = float(row["odds"])
        except (KeyError, TypeError, ValueError):
            continue
        if not _valid_probability(model_prob) or odds <= 1:
            continue
        market_prob = row.get("market_prob")
        if not _valid_probability(market_prob):
            market_prob = 1.0 / odds  # сырая implied-вероятность с маржой
        model_probs.append(model_prob)
        market_probs.append(float(market_prob))
        outcomes.append(1.0 if status == "won" else 0.0)

    if not model_probs:
        return {"count": 0}

    return {
        "count": len(outcomes),
        "brier_model": brier_score(model_probs, outcomes),
        "log_loss_model": log_loss(model_probs, outcomes),
        "brier_market": brier_score(market_probs, outcomes),
        "log_loss_market": log_loss(market_probs, outcomes),
    }
