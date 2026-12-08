# calibration.py
"""Market-Aware Ensemble: Logistic Stacking и динамические fallback-веса.

Модуль чистый (только math из stdlib, без numpy/scipy/sklearn): обучение
идёт градиентным спуском по логистической функции потерь с L2-регуляризацией.

Итоговая вероятность ансамбля:

    P_final = σ(a + b1·logit(P_model) + b2·logit(P_market))

Модель обучается отдельно по каждой связке (sport, market_type) на
скользящем окне последних STACK_WINDOW_MAX завершённых прогнозов.

Холодный старт и защита от переобучения: пока по рынку накоплено меньше
MIN_TRAINING_SAMPLE завершённых прогнозов — либо пока Brier Score
обученного stacking не лучше Brier Score простого микса — итог смещён
к рынку фиксированными весами FALLBACK_MODEL_WEIGHT / FALLBACK_MARKET_WEIGHT.
По мере накопления качественной статистики вес stacking растёт плавно
(зрелость выборки × качество против fallback-микса).
"""
import math

# Скользящее окно обучения: столько последних завершённых прогнозов по
# связке (sport, market_type) попадает в выборку (не более 500; выборки
# короче 300 тоже обучаются, если проходят порог MIN_TRAINING_SAMPLE).
STACK_WINDOW_MIN = 300
STACK_WINDOW_MAX = 500

# Холодный старт: меньше завершённых прогнозов по рынку — обучаться рано,
# используем фиксированный микс со смещением к рынку.
MIN_TRAINING_SAMPLE = 50
FALLBACK_MODEL_WEIGHT = 0.25
FALLBACK_MARKET_WEIGHT = 0.75

# Градиентный спуск.
LEARNING_RATE = 0.05
L2_PENALTY = 0.01
MAX_ITERATIONS = 800
CONVERGENCE_TOLERANCE = 1e-8

# Насколько (в долях Brier) stacking должен быть лучше fallback-микса,
# чтобы считаться «качественной статистикой»; margin растёт линейно
# внутри QUALITY_MARGIN_RANGE при переходе от порога к полному окну.
QUALITY_MARGIN = 0.002

# Out-of-fold оценка качества stacking: чтобы сравнение stacking против
# fallback не было in-sample (обучение и оценка на одной выборке всегда
# склонны завышать пользу более гибкой модели), окно делится по времени:
# мета-модель обучается на старшем OOF_TRAIN_FRACTION окна, а Brier
# сравнивается только на самом свежем остатке, который стекер не видел.
OOF_TRAIN_FRACTION = 0.7
OOF_MIN_EVAL_SAMPLE = 30

_CLIP_EPSILON = 1e-6


def logit(probability):
    """logit(p) = ln(p / (1 - p)) с клиппированием вырожденных значений."""
    p = min(max(float(probability), _CLIP_EPSILON), 1.0 - _CLIP_EPSILON)
    return math.log(p / (1.0 - p))


def sigmoid(z):
    """Численно устойчивая логистическая функция."""
    if z >= 0.0:
        return 1.0 / (1.0 + math.exp(-z))
    ez = math.exp(z)
    return ez / (1.0 + ez)


def _valid_probability(value):
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and 0.0 < float(value) < 1.0
    )


def train_logistic_stacker(
    samples,
    learning_rate=LEARNING_RATE,
    l2_penalty=L2_PENALTY,
    max_iterations=MAX_ITERATIONS,
):
    """Обучает (a, b1, b2) на выборке (P_model, P_market, outcome).

    samples — пары вероятностей модели и рынка плюс бинарный исход.
    Признаки — logit-вероятности; инициализация нейтральная
    (a = 0, b1 = b2 = 0.5), шаг фиксированный, L2-регуляризация давит
    только на коэффициенты b1 и b2 (свободный член не штрафуется).
    Возвращает None, если выборка пуста или некорректна.
    """
    features = []
    outcomes = []
    for sample in samples:
        try:
            model_prob, market_prob, outcome = sample
        except (TypeError, ValueError):
            return None
        if not _valid_probability(model_prob) or not _valid_probability(
            market_prob
        ):
            return None
        if outcome not in (0, 1, 0.0, 1.0):
            return None
        features.append((logit(model_prob), logit(market_prob)))
        outcomes.append(float(outcome))

    if not features:
        return None

    intercept = 0.0
    weight_model = 0.5
    weight_market = 0.5
    n = float(len(features))
    for _ in range(max_iterations):
        gradient_a = 0.0
        gradient_b1 = 0.0
        gradient_b2 = 0.0
        for (x1, x2), y in zip(features, outcomes):
            prediction = sigmoid(intercept + weight_model * x1 + weight_market * x2)
            error = prediction - y
            gradient_a += error
            gradient_b1 += error * x1
            gradient_b2 += error * x2
        update_a = learning_rate * gradient_a / n
        update_b1 = learning_rate * (gradient_b1 / n + l2_penalty * weight_model)
        update_b2 = learning_rate * (gradient_b2 / n + l2_penalty * weight_market)
        intercept -= update_a
        weight_model -= update_b1
        weight_market -= update_b2
        if max(abs(update_a), abs(update_b1), abs(update_b2)) < CONVERGENCE_TOLERANCE:
            break
    return intercept, weight_model, weight_market


def fallback_probability(model_prob, market_prob):
    """Фиксированный микс холодного старта: 0.25·модель + 0.75·рынок."""
    return (
        FALLBACK_MODEL_WEIGHT * float(model_prob)
        + FALLBACK_MARKET_WEIGHT * float(market_prob)
    )


def stacking_probability(weights, model_prob, market_prob):
    """σ(a + b1·logit(P_model) + b2·logit(P_market)) по обученным весам."""
    intercept, weight_model, weight_market = weights
    z = (
        intercept
        + weight_model * logit(model_prob)
        + weight_market * logit(market_prob)
    )
    return sigmoid(z)


def _mean_brier(probabilities, outcomes):
    return sum(
        (p - y) ** 2 for p, y in zip(probabilities, outcomes)
    ) / len(probabilities)


def _oof_quality(samples):
    """Brier stacking против fallback на временно отложенном отрезке.

    Окно (хронологический порядок) делится: стекер обучается только на
    старшей части, а сравнение Brier идёт на самом свежем остатке,
    который стекер не видел. Возвращает (brier_stacking, brier_fallback)
    или None, когда отложенного отрезка слишком мало для честного
    сравнения — тогда качество считается недоказанным (вес stacking 0).
    """
    train_end = int(len(samples) * OOF_TRAIN_FRACTION)
    eval_start = max(train_end, len(samples) - OOF_MIN_EVAL_SAMPLE)
    if eval_start <= train_end:
        return None
    train = samples[:eval_start]
    holdout = samples[eval_start:]
    weights = train_logistic_stacker(train)
    if weights is None:
        return None
    outcomes = [float(y) for _, _, y in holdout]
    brier_stacking = _mean_brier(
        [stacking_probability(weights, m, k) for m, k, _ in holdout],
        outcomes,
    )
    brier_fallback = _mean_brier(
        [fallback_probability(m, k) for m, k, _ in holdout],
        outcomes,
    )
    return brier_stacking, brier_fallback


def ensemble_probability(model_prob, market_prob, samples=None):
    """Итоговая вероятность ансамбля и её источник.

    samples — завершённые прогнозы связки (sport, market_type) в
    хронологическом порядке: кортежи (P_model, P_market, outcome).

    Правила:
      - без рыночной вероятности возвращается чистая модель;
      - холодный старт (len(samples) < MIN_TRAINING_SAMPLE) —
        фиксированный микс 0.25/0.75 в пользу рынка;
      - дальше обучается stacking на окне последних STACK_WINDOW_MAX
        прогнозов, и итог плавно переходит от fallback-микса к stacking:
        вес = зрелость_выборки × качество_против_fallback. Слабый
        Brier Score stacking оставляет вес у рынка.

    Возвращает (final_prob, source), где source — «raw» | «fallback» |
    «stacking» | «blended».
    """
    if not _valid_probability(model_prob):
        return None, "raw"
    if not _valid_probability(market_prob):
        return float(model_prob), "raw"

    fallback = fallback_probability(model_prob, market_prob)
    if samples is None or len(samples) < MIN_TRAINING_SAMPLE:
        return fallback, "fallback"

    window = list(samples[-STACK_WINDOW_MAX:])
    weights = train_logistic_stacker(window)
    if weights is None:
        return fallback, "fallback"

    # Качество сравнивается out-of-fold: стекер оценивается только на
    # свежем отрезке, который не участвовал в обучении. In-sample
    # сравнение (обучение и оценка на одном окне) систематически
    # завышало пользу более гибкого stacking — заменено честным.
    oof = _oof_quality(window)
    if oof is None:
        return fallback, "fallback"
    brier_stacking, brier_fallback = oof

    # Зрелость: 0 на пороге MIN_TRAINING_SAMPLE, 1 при полном окне.
    n = len(samples)
    maturity = min(
        1.0,
        max(
            0.0,
            (n - MIN_TRAINING_SAMPLE)
            / (STACK_WINDOW_MIN - MIN_TRAINING_SAMPLE),
        ),
    )
    # Качество: 0, если stacking не лучше fallback; 1 — когда выигрыш
    # по Brier достигает QUALITY_MARGIN; линейно между.
    quality = min(
        1.0,
        max(
            0.0,
            (brier_fallback - brier_stacking) / QUALITY_MARGIN,
        ),
    )
    stacking_weight = maturity * quality
    if stacking_weight <= 0.0:
        return fallback, "fallback"
    if stacking_weight >= 1.0:
        return stacking_probability(weights, model_prob, market_prob), "stacking"

    final = (
        (1.0 - stacking_weight) * fallback
        + stacking_weight
        * stacking_probability(weights, model_prob, market_prob)
    )
    return final, "blended"


class EnsembleCalibrator:
    """Кэширующий фасад над ensemble_probability для прогона прогнозов.

    За один пересчёт линии приложение анализирует сотни рынков: выборка
    каждой связки (sport, market_type) читается из базы один раз и
    переиспользуется до следующего clear_cache() (сброс между прогонами
    прогнозов, как у кэша командной статистики).
    """

    def __init__(self, row_loader=None):
        self._row_loader = row_loader
        self._samples = {}

    def _load_samples(self, sport, market_type):
        if self._row_loader is not None:
            rows = self._row_loader(sport, market_type)
        else:
            import database

            rows = database.get_settled_prediction_rows(
                sport, limit=STACK_WINDOW_MAX
            )
        samples = []
        for row in rows:
            if row.get("market_type") != market_type:
                continue
            model_prob = row.get("raw_model_prob")
            market_prob = row.get("market_prob")
            if model_prob is None:
                model_prob = row.get("model_prob")
            if not _valid_probability(model_prob) or not _valid_probability(
                market_prob
            ):
                continue
            samples.append((float(model_prob), float(market_prob), row["outcome"]))
        return samples

    def final_probability(self, sport, market_type, model_prob, market_prob):
        """Вероятность ансамбля; без истории рынок не нужен вовсе."""
        if not _valid_probability(market_prob):
            return float(model_prob) if _valid_probability(model_prob) else None
        try:
            samples = self._samples[(sport, market_type)]
        except KeyError:
            try:
                samples = self._load_samples(sport, market_type)
            except Exception:
                samples = []
            self._samples[(sport, market_type)] = samples
        probability, _ = ensemble_probability(
            model_prob, market_prob, samples
        )
        return probability

    def clear_cache(self):
        self._samples.clear()
