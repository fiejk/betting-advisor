# admission.py
"""Строгий фильтр допуска ставки: BET ONLY WHEN THE DATA SUPPORTS IT.

Модуль чистый (stdlib) и не обращается к базе: решение принимается
только по фактически рассчитанным значениям — вероятностям, EV,
надёжности калибровки и неопределённости. Он не «улучшает» прогноз:
его задача — последовательно проверить кандидата и честно отказать,
если хотя бы одно критическое условие не выполнено.

Ключевое правило неопределённости: перевес модели над рынком (edge)
должен выходить за половину ширины 95%-интервала Вильсона. Перевес,
который меньше собственного шума оценки, не является подтверждённым
преимуществом — статус VALUE в этом случае невозможен.

Проверки не ослабляются автоматически ради количества ставок: порог
калибровки и карантин рынка приходят из quality_monitor и могут только
ужесточить решение.
"""
import math

import calibration

# Качество калибровки связки (sport, market_type), ниже которого рынок
# не считается проверенным. Brier 0.25 — уровень «всегда 50/50»: хуже
# него прогноз на бинарном рынке бесполезен. ECE 0.10 — среднее
# расхождение заявленных и фактических частот больше 10 п.п.
MAX_ACCEPTED_BRIER = 0.25
MAX_ACCEPTED_ECE = 0.10

# Перевес модели над рынком больше этого порога — не «золотая находка»,
# а красный флаг: рынок в среднем эффективнее, и столь большое
# расхождение почти всегда означает ошибку модели или данных.
MAX_SANE_EDGE_PP = 25.0

# Подозрительная линия: маржа выше этого уровня означает либо ошибку
# источника, либо неполную линию — no-vig вероятности недостоверны.
MAX_TRUSTED_MARGIN = 0.20

# Пороги уровня подтверждённости. Это не «гарантия прохода»: уровень
# описывает, насколько надёжно оценена сама вероятность.
CONF_HIGH_SAMPLE = 300
CONF_HIGH_UNCERTAINTY_PP = 5.0
CONF_HIGH_BRIER = 0.22
CONF_HIGH_ECE = 0.05
CONF_MEDIUM_SAMPLE = 100
CONF_MEDIUM_UNCERTAINTY_PP = 8.0

CONFIDENCE_HIGH = "Высокая"
CONFIDENCE_MEDIUM = "Средняя"
CONFIDENCE_LOW = "Низкая"


def _finite(value):
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
    )


def confidence_level(advice):
    """Уровень подтверждённости оценки: Высокая / Средняя / Низкая / None.

    Основан на объёме независимой выборки, ширине интервала
    неопределённости и фактическом качестве калибровки. None — когда
    данных для оценки уровня нет вовсе.
    """
    sample_count = advice.get("sample_count")
    uncertainty_pp = advice.get("uncertainty_pp")
    brier = advice.get("brier")
    ece = advice.get("ece")
    if not isinstance(sample_count, int) or isinstance(sample_count, bool):
        return None
    if sample_count < CONF_MEDIUM_SAMPLE:
        return CONFIDENCE_LOW
    if (
        uncertainty_pp is not None
        and _finite(uncertainty_pp)
        and uncertainty_pp <= CONF_MEDIUM_UNCERTAINTY_PP
    ):
        if (
            sample_count >= CONF_HIGH_SAMPLE
            and uncertainty_pp <= CONF_HIGH_UNCERTAINTY_PP
            and _finite(brier) and brier <= CONF_HIGH_BRIER
            and _finite(ece) and ece <= CONF_HIGH_ECE
        ):
            return CONFIDENCE_HIGH
        return CONFIDENCE_MEDIUM
    return CONFIDENCE_LOW


def evaluate_admission(advice, preset, market_status=None, quarantine=None):
    """Последовательный допуск кандидата: статус, подтверждённость, причины.

    advice — словарь от build_main_advice (вероятности, EV, линия,
    надёжность); preset — пресет стратегии; market_status — статус
    качества рынка от quality_monitor («ok» / «warning» /
    «quarantined» / None); quarantine — булево совместимость со старым
    API (True эквивалентно market_status == «quarantined»).

    Возвращает словарь:
      status         VALUE / ОЖИДАНИЕ / НЕТ СТАВКИ
      confidence     Высокая / Средняя / Низкая / None
      passed         список пройденных проверок (человекочитаемо)
      blockers       список невыполненных критических условий
      edge_confirmed булево: перевес пережил собственную неопределённость
    """
    checks = []
    blockers = []

    def passed(text):
        checks.append({"ok": True, "text": text})

    def blocked(text):
        blockers.append(text)
        checks.append({"ok": False, "text": text})

    model_prob = advice.get("model_prob")
    market_prob = advice.get("market_prob")
    ev = advice.get("ev")
    edge_pp = advice.get("edge_pp")
    sample_count = advice.get("sample_count")
    uncertainty_pp = advice.get("uncertainty_pp")
    brier = advice.get("brier")
    ece = advice.get("ece")
    calibration_status = advice.get("calibration_status")

    # 0. Сама оценка вероятности должна существовать: без неё допуск
    #    невозможен, и это жёсткий отказ, а не ожидание.
    if model_prob is None:
        blocked("Нет оценки вероятности модели — данных для расчёта нет.")

    # 1. Актуальный коэффициент букмекера.
    if advice.get("is_model_line"):
        blocked("Линия букмекера недоступна — цена взята из линии модели.")
    elif advice.get("odds_stale"):
        blocked("Коэффициент устарел: котировка старше допустимого срока.")
    else:
        passed("Актуальный коэффициент букмекера.")

    # 2. Подтверждение рынком: no-vig вероятность рынка должна быть.
    if market_prob is None:
        blocked("Нет рыночной вероятности без маржи — перевес не с чем сравнить.")
    else:
        passed("Есть рыночная вероятность без маржи для сравнения.")

    # 3. Достаточная обучающая выборка по рынку.
    if not isinstance(sample_count, int) or isinstance(sample_count, bool):
        blocked("Нет данных о числе наблюдений по рынку.")
    elif sample_count < calibration.MIN_TRAINING_SAMPLE:
        blocked(
            f"Мало наблюдений по рынку: {sample_count} из "
            f"{calibration.MIN_TRAINING_SAMPLE} необходимых."
        )
    else:
        passed(f"Достаточная выборка по рынку: {sample_count} наблюдений.")

    # 4. Преимущество подтверждено на независимом тестировании.
    if calibration_status in (None, "холодный старт", "fallback к рынку"):
        blocked(
            "Ансамбль не подтверждён на независимых данных по этому рынку "
            f"(статус калибровки: {calibration_status or 'нет данных'})."
        )
    else:
        passed("Ансамбль подтверждён на независимом тесте (OOF-оценка).")

    # 5. Положительный EV выше порога стратегии.
    if ev is None:
        blocked("EV не рассчитан — допуска нет.")
    elif ev <= 0:
        blocked(f"EV неположительный: {ev * 100:+.1f}%.")
    elif ev < preset["min_ev"]:
        blocked(
            f"EV {ev * 100:+.1f}% ниже порога стратегии "
            f"{preset['min_ev'] * 100:+.1f}%."
        )
    else:
        passed(f"EV {ev * 100:+.1f}% выше порога стратегии.")

    # 6. Перевес над рыночной вероятностью. «Не рассчитан» (нет линии
    #    или рынка) — мягкий отказ; «рассчитан и ≤ 0» — жёсткий.
    if edge_pp is None:
        blocked("Перевес над рынком не рассчитан — нет рыночной вероятности.")
    elif not _finite(edge_pp) or edge_pp <= 0:
        blocked("Перевеса над рынком нет (edge ≤ 0).")
    else:
        passed(f"Перевес над рынком: {edge_pp:+.1f} п.п.")

    # 7. Перевес должен пережить собственную неопределённость:
    #    нижняя граница интервала преимущества положительна.
    edge_confirmed = (
        edge_pp is not None
        and _finite(edge_pp)
        and edge_pp > 0
        and uncertainty_pp is not None
        and _finite(uncertainty_pp)
        and edge_pp > uncertainty_pp
    )
    if edge_pp is not None and _finite(edge_pp) and edge_pp > 0:
        if uncertainty_pp is None:
            blocked(
                "Неопределённость оценки не рассчитана (мало данных) — "
                "перевес не подтверждён."
            )
        elif edge_confirmed:
            passed(
                "Перевес больше неопределённости: "
                f"{edge_pp:+.1f} п.п. против ±{uncertainty_pp:.1f} п.п."
            )
        else:
            blocked(
                f"Перевес {edge_pp:+.1f} п.п. не выходит за шум оценки "
                f"±{uncertainty_pp:.1f} п.п. — преимущество не подтверждено."
            )

    # 8. Качество калибровки связки.
    if _finite(brier) and brier >= MAX_ACCEPTED_BRIER:
        blocked(f"Качество калибровки рынка недопустимо (Brier {brier:.3f}).")
    elif _finite(ece) and ece > MAX_ACCEPTED_ECE:
        blocked(f"Калибровка рынка смещена (ECE {ece * 100:.1f} п.п.).")
    else:
        passed("Качество калибровки рынка в допустимых пределах.")

    # 9. Согласованность с рынком: слишком большой перевес — флаг ошибки.
    if edge_pp is not None and _finite(edge_pp) and edge_pp > MAX_SANE_EDGE_PP:
        blocked(
            f"Перевес {edge_pp:+.1f} п.п. неправдоподобно велик: рынок "
            "знает больше, вероятна ошибка модели или данных."
        )
    else:
        passed("Перевес правдоподобен относительно эффективности рынка.")

    # 10. Статус качества рынка (карантин/предупреждение от мониторинга).
    if quarantine is True:
        market_status = "quarantined"
    if market_status == "quarantined":
        blocked(
            "Рынок временно отключён от VALUE: мониторинг зафиксировал "
            "деградацию качества."
        )
    elif market_status == "warning":
        blocked(
            "Мониторинг качества рынка показал предупреждение — "
            "перевес не считается подтверждённым."
        )
    elif market_status == "ok":
        passed("Мониторинг качества рынка: без замечаний.")

    if blockers:
        status = "НЕТ СТАВКИ" if _is_hard_failure(advice, blockers) else "ОЖИДАНИЕ"
    else:
        status = "VALUE"
    return {
        "status": status,
        "confidence": confidence_level(advice),
        "passed": checks,
        "blockers": blockers,
        "edge_confirmed": edge_confirmed,
    }


def _is_hard_failure(advice, blockers):
    """Отказ «НЕТ СТАВКИ» против «ОЖИДАНИЕ» по характеру блокировки.

    ОЖИДАНИЕ — перевес возможен, но пока не подтверждён (мало данных,
    шумная оценка, устаревшая линия, мягкое предупреждение мониторинга).
    НЕТ СТАВКИ — математического ожидания нет либо данные противоречат
    сами себе (EV не дошёл до порога, перевеса нет, перевес неправдоподобен,
    калибровка рынка недопустима, карантин).
    """
    hard_markers = (
        "Нет оценки вероятности модели",
        "EV неположительный",
        "ниже порога стратегии",
        "Перевеса над рынком нет",
        "неправдоподобно велик",
        "Качество калибровки рынка недопустимо",
        "Калибровка рынка смещена",
        "временно отключён от VALUE",
    )
    return any(any(marker in text for marker in hard_markers) for text in blockers)
