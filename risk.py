# risk.py
"""Управление размером ставки: Fractional Kelly плюс жёсткие лимиты риска.

Kelly из стратегии (predictor.recommended_kelly_fraction) задаёт базовую
долю банка; этот модуль только СНИЖАЕТ её по фактическому состоянию
истории ставок. Никаких повышений после проигрышей нет и не будет:
после серии минусов доля урезается, а не растёт.

Лимиты (доли банка):
  per-bet   — берётся из пресета стратегии (max_fraction);
  day       — суммарный риск за календарный день;
  week      — суммарный риск за последние 7 дней;
  exposure  — суммарный риск всех незаселённых ставок;
  league    — риск незаселённых ставок одной лиги;
  fixture   — не более одной ставки на матч (коррелированные исходы
              одного события умножают риск без диверсификации).

Снимок состояния (build_snapshot) считается чистой функцией по строкам
журнала; при отсутствии подтверждённого преимущества доля и так равна
нулю (это гарантирует admission-фильтр).
"""
from datetime import timedelta

# Суммарный риск за день / неделю / все незаселённые ставки.
DAILY_RISK_CAP = 0.10
WEEKLY_RISK_CAP = 0.25
PENDING_EXPOSURE_CAP = 0.30
# Риск незаселённых ставок одной лиги и ставок на один матч.
LEAGUE_PENDING_CAP = 0.15
MAX_BETS_PER_FIXTURE = 1
# После стольких проигрышей подряд доля урезается вдвое.
LOSS_STREAK_FOR_REDUCTION = 3
LOSS_STREAK_REDUCTION = 0.5


def _finite(value):
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
    ) and value == value and value not in (float("inf"), float("-inf"))


def _row_created(row, tzinfo):
    value = row.get("created_at")
    if hasattr(value, "tzinfo"):
        moment = value
    elif isinstance(value, str):
        from datetime import datetime

        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tzinfo)
    return moment


def _fixture_key(row):
    return (
        row.get("sport"),
        str(row.get("external_event_id")),
    )


def build_snapshot(rows, now, deposit):
    """Снимок риска по строкам журнала (pending + осевшие за неделю).

    rows — строки с полями predictions_history: status, created_at,
    stake_fraction, odds, league_name, sport, external_event_id.
    deposit нужен только для человекочитаемых сумм в заметках.
    """
    tzinfo = now.tzinfo
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = now - timedelta(days=7)

    daily_staked = 0.0
    weekly_staked = 0.0
    pending_exposure = 0.0
    pending_by_fixture = {}
    pending_by_league = {}
    settled = []

    for row in rows or []:
        created = _row_created(row, tzinfo)
        stake = row.get("stake_fraction")
        stake = float(stake) if _finite(stake) and stake and stake > 0 else 0.0
        status = row.get("status")
        if created is not None:
            if created >= day_start:
                daily_staked += stake
            if created >= week_start:
                weekly_staked += stake
        if status == "pending":
            pending_exposure += stake
            pending_by_fixture[_fixture_key(row)] = (
                pending_by_fixture.get(_fixture_key(row), 0) + 1
            )
            league = row.get("league_name") or "Unknown"
            pending_by_league[league] = (
                pending_by_league.get(league, 0.0) + stake
            )
        elif status in ("won", "lost"):
            settled_at = row.get("settled_at") or created
            if hasattr(settled_at, "tzinfo") and settled_at.tzinfo is None:
                settled_at = settled_at.replace(tzinfo=tzinfo)
            settled.append((settled_at or created, status))

    settled = [
        (moment, status) for moment, status in settled if moment is not None
    ]
    settled.sort(key=lambda pair: pair[0], reverse=True)
    loss_streak = 0
    for _, status in settled:
        if status == "lost":
            loss_streak += 1
        else:
            break

    return {
        "daily_staked": daily_staked,
        "weekly_staked": weekly_staked,
        "pending_exposure": pending_exposure,
        "pending_by_fixture": pending_by_fixture,
        "pending_by_league": pending_by_league,
        "loss_streak": loss_streak,
        "deposit": deposit,
        "now": now,
    }


def apply_risk_limits(
    stake_fraction, snapshot, fixture_key=None, league=None,
    preset_max_fraction=0.05,
):
    """Снижает долю Kelly по лимитам. Возвращает (доля, заметки).

    fixture_key — кортеж идентификации матча (sport, external_event_id);
    league — название лиги для лимита концентрации. Каждый лимит либо
    срезает долю до остатка бюджета, либо обнуляет её; все срабатывания
    объясняются в заметках. Доля никогда не повышается.
    """
    fraction = float(stake_fraction or 0.0)
    if fraction <= 0.0:
        return 0.0, []
    notes = []

    def cap(limit, note):
        nonlocal fraction
        if limit < fraction:
            fraction = limit
        notes.append(note)

    # 1. Лимит одной ставки из пресета стратегии.
    cap(
        preset_max_fraction,
        f"Лимит одной ставки: {preset_max_fraction * 100:.1f}% банка.",
    )

    # 2. Дневной лимит риска.
    daily_left = DAILY_RISK_CAP - snapshot["daily_staked"]
    if daily_left <= 0:
        cap(
            0.0,
            f"Дневной лимит риска ({DAILY_RISK_CAP * 100:.0f}% банка) "
            "исчерпан — новая ставка запрещена.",
        )
    else:
        cap(
            daily_left,
            f"Остаток дневного лимита риска: {daily_left * 100:.1f}% банка.",
        )

    # 3. Недельный лимит риска.
    weekly_left = WEEKLY_RISK_CAP - snapshot["weekly_staked"]
    if weekly_left <= 0:
        cap(
            0.0,
            f"Недельный лимит риска ({WEEKLY_RISK_CAP * 100:.0f}% банка) "
            "исчерпан — новая ставка запрещена.",
        )
    else:
        cap(
            weekly_left,
            f"Остаток недельного лимита риска: {weekly_left * 100:.1f}% банка.",
        )

    # 4. Общая экспозиция незаселённых ставок.
    exposure_left = PENDING_EXPOSURE_CAP - snapshot["pending_exposure"]
    if exposure_left <= 0:
        cap(
            0.0,
            "Общая экспозиция незаселённых ставок достигла лимита "
            f"({PENDING_EXPOSURE_CAP * 100:.0f}% банка).",
        )
    else:
        cap(
            exposure_left,
            f"Остаток лимита экспозиции: {exposure_left * 100:.1f}% банка.",
        )

    # 5. Концентрация на матче: не больше одной ставки на событие.
    if fixture_key is not None:
        fixture_bets = snapshot["pending_by_fixture"].get(fixture_key, 0)
        if fixture_bets >= MAX_BETS_PER_FIXTURE:
            cap(
                0.0,
                "На этот матч уже есть незаселённая ставка — вторая "
                "запрещена (коррелированный риск).",
            )

    # 6. Концентрация на лиге.
    if league is not None:
        league_pending = snapshot["pending_by_league"].get(league, 0.0)
        league_left = LEAGUE_PENDING_CAP - league_pending
        if league_left <= 0:
            cap(
                0.0,
                f"Лимит риска по лиге «{league}» исчерпан — ставка "
                "запрещена (концентрация).",
            )
        else:
            cap(
                league_left,
                f"Остаток лимита риска по лиге «{league}»: "
                f"{league_left * 100:.1f}% банка.",
            )

    # 7. После серии проигрышей доля не растёт, а урезается.
    if snapshot["loss_streak"] >= LOSS_STREAK_FOR_REDUCTION:
        reduced = fraction * LOSS_STREAK_REDUCTION
        if reduced < fraction:
            fraction = reduced
        notes.append(
            f"Серия из {snapshot['loss_streak']} проигрышей подряд: доля "
            f"ставки снижена до {LOSS_STREAK_REDUCTION * 100:.0f}% от "
            "расчётной (без повышения после минусов)."
        )

    fraction = max(0.0, fraction)
    return fraction, notes
