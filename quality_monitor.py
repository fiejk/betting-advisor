# quality_monitor.py
"""Мониторинг качества по связкам (sport, market_type) и карантин рынков.

Каждый рынок оценивается по осевшим кандидатам из analysis_log — то есть
по ВСЕМ проанализированным прогнозам, а не только по принятым ставкам:
выборка только из VALUE-сигналов смещена и деградацию не покажет.

Статусы рынка:
  ok           — качество в норме, VALUE разрешён;
  warning      — свежая деградация или заметное смещение калибровки:
                 VALUE запрещён (ОЖИДАНИЕ), рынок под наблюдением;
  quarantined  — рынок статистически бесполезен (Brier не лучше
                 «всегда 50/50») либо деградация сильная: VALUE запрещён;
  insufficient — меньше MIN_TRAINING_SAMPLE осевших кандидатов:
                 допуск уже запрещает VALUE по объёму выборки.

Метрики считаются по итоговой (ансамблевой) вероятности model_prob,
которая реально транслируется в рекомендации.
"""
import math

import calibration
import model_evaluator

# Сколько последних осевших кандидатов образуют «свежее» окно.
RECENT_WINDOW = 100
# Минимум кандидатов в свежем окне, чтобы сравнение с прошлым имело смысл.
MIN_RECENT_SAMPLE = 30
# Свежий Brier хуже базового на столько (в долях) — предупреждение.
DEGRADATION_WARNING = 0.015
# Свежий Brier хуже базового на столько — карантин.
DEGRADATION_QUARANTINE = 0.04
# Абсолютный уровень «бесполезного» прогноза на бинарном рынке.
USELESS_BRIER = 0.25

STATUS_OK = "ok"
STATUS_WARNING = "warning"
STATUS_QUARANTINED = "quarantined"
STATUS_INSUFFICIENT = "insufficient"

_STATUS_TEXT = {
    STATUS_OK: "Качество рынка в норме",
    STATUS_WARNING: "Предупреждение: качество рынка ухудшается",
    STATUS_QUARANTINED: "Карантин: рынок временно отключён от VALUE",
    STATUS_INSUFFICIENT: "Недостаточно осевших кандидатов для оценки",
}

_cache = {}


def clear_quality_cache():
    """Сброс кэша отчётов (между прогонами прогнозов)."""
    _cache.clear()


def status_text(status):
    return _STATUS_TEXT.get(status)


def _finite(value):
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def _row_probability(row):
    """Итоговая вероятность кандидата; None без валидного значения."""
    value = row.get("model_prob")
    if not model_evaluator.is_valid_probability(value):
        return None
    return float(value)


def _row_outcome(row):
    status = row.get("status")
    if status == "won":
        return 1.0
    if status in ("lost", "push"):
        # push исключается из калибровочных метрик (исход не определён).
        return None if status == "push" else 0.0
    return None


def market_report(rows):
    """Отчёт по одному рынку: метрики + статус качества.

    rows — осевшие кандидаты одного (sport, market_type) в
    хронологическом порядке (database.get_settled_analysis_rows).
    Деградация сравнивает Brier свежего окна с Brier предшествующего
    периода на тех же принципах; оба значения честно возвращаются.
    """
    usable = [
        (row, _row_probability(row), _row_outcome(row))
        for row in rows
    ]
    usable = [
        (row, probability, outcome)
        for row, probability, outcome in usable
        if probability is not None and outcome is not None
    ]

    report = {
        "sample_count": len(usable),
        "brier": None,
        "brier_recent": None,
        "brier_older": None,
        "log_loss": None,
        "ece": None,
        "roi": None,
        "value_roi": None,
        "value_bets": 0,
        "clv": None,
        "status": STATUS_INSUFFICIENT,
        "reason": status_text(STATUS_INSUFFICIENT),
    }
    if len(usable) < calibration.MIN_TRAINING_SAMPLE:
        return report

    probabilities = [probability for _, probability, _ in usable]
    outcomes = [outcome for _, _, outcome in usable]
    metrics = model_evaluator.evaluate_probability_set(
        probabilities, outcomes
    )
    report["brier"] = metrics["brier"]
    report["log_loss"] = metrics["log_loss"]
    report["ece"] = metrics["ece"]

    roi, value_bets = model_evaluator.flat_stake_roi(
        [row for row, _, _ in usable], probabilities
    )
    report["roi"] = roi
    report["value_bets"] = value_bets
    report["clv"] = model_evaluator.mean_clv(
        [row for row, _, _ in usable]
    )

    recent = usable[-RECENT_WINDOW:]
    older = usable[:-RECENT_WINDOW]
    if len(recent) >= MIN_RECENT_SAMPLE:
        recent_metrics = model_evaluator.evaluate_probability_set(
            [probability for _, probability, _ in recent],
            [outcome for _, _, outcome in recent],
        )
        report["brier_recent"] = recent_metrics["brier"]
        if len(older) >= MIN_RECENT_SAMPLE:
            older_metrics = model_evaluator.evaluate_probability_set(
                [probability for _, probability, _ in older],
                [outcome for _, _, outcome in older],
            )
            report["brier_older"] = older_metrics["brier"]

    report["status"], report["reason"] = _assess_status(report)
    return report


def _assess_status(report):
    """Правила карантина: абсолютное качество и свежая деградация."""
    brier = report["brier"]
    recent = report["brier_recent"]
    older = report["brier_older"]
    ece = report["ece"]

    if _finite(recent) and recent >= USELESS_BRIER:
        return (
            STATUS_QUARANTINED,
            f"Свежий Brier {recent:.3f} не лучше «всегда 50/50» — прогнозы "
            "рынка бесполезны.",
        )
    if _finite(brier) and brier >= USELESS_BRIER:
        return (
            STATUS_QUARANTINED,
            f"Brier {brier:.3f} не лучше «всегда 50/50» — прогнозы рынка "
            "бесполезны.",
        )
    if (
        _finite(recent) and _finite(older)
        and recent - older >= DEGRADATION_QUARANTINE
    ):
        return (
            STATUS_QUARANTINED,
            f"Сильная деградация: Brier свежего окна {recent:.3f} против "
            f"{older:.3f} ранее.",
        )
    if (
        _finite(recent) and _finite(older)
        and recent - older >= DEGRADATION_WARNING
    ):
        return (
            STATUS_WARNING,
            f"Качество ухудшается: Brier свежего окна {recent:.3f} против "
            f"{older:.3f} ранее.",
        )
    if _finite(ece) and ece > 0.10:
        return (
            STATUS_WARNING,
            f"Калибровка смещена: ECE {ece * 100:.1f} п.п.",
        )
    return STATUS_OK, status_text(STATUS_OK)


def _default_rows_loader(sport, market_type):
    import database

    return database.get_settled_analysis_rows(
        sport, market_type=market_type, limit=1000
    )


def assess_market(sport, market_type, rows_loader=None):
    """Статус качества рынка с кэшем на прогон; сбои БД → insufficient.

    Любая ошибка базы не должна ломать прогноз: рынок в этом случае
    честно помечается недостаточно оценённым, что лишь запрещает VALUE.
    """
    key = (sport, market_type)
    if key in _cache:
        return _cache[key]
    loader = rows_loader or _default_rows_loader
    try:
        report = market_report(loader(sport, market_type))
    except Exception:
        report = {
            "sample_count": None,
            "brier": None, "brier_recent": None, "brier_older": None,
            "log_loss": None, "ece": None, "roi": None, "value_roi": None,
            "value_bets": 0, "clv": None,
            "status": STATUS_INSUFFICIENT,
            "reason": "Отчёт о качестве рынка недоступен (ошибка базы).",
        }
    _cache[key] = report
    return report
