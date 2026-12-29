"""Дополнительная тренировка из очереди: проверка слота, Park и дедлайны."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from . import database as db
from . import park_schedule
from .config import PARK_NAME, PARK_PRICE_RUB, settings

logger = logging.getLogger(__name__)

EXTRA_CAPACITY = 3
PLAYER_DEADLINE_LOCK_SECONDS = 270 * 60  # 4,5 часа до старта
PARK_CUTOFF_SECONDS = 240 * 60           # 4 часа до слота
MIN_DECISION_SECONDS = 30 * 60
HORIZON_DAYS = 30
LEVEL_LABELS = {"free": "свободно", "busy": "пробки", "jam": "сильные пробки"}

GetCourts = Callable[[int, int], Awaitable[list[int]]]


def _distribute(total: int) -> int:
    return int(total)


def slot_local(slot_start: int) -> datetime:
    return datetime.fromtimestamp(slot_start, tz=settings.timezone)


def park_cutoff_for(slot_start: int) -> int:
    """Крайний срок брони: за 4 часа, а для утренних слотов 07–10 — до 20:00 вчера."""
    local = slot_local(slot_start)
    if 7 <= local.hour <= 10:
        prev_day = (local.date() - timedelta(days=1))
        cutoff = datetime(prev_day.year, prev_day.month, prev_day.day, 20, 0, tzinfo=settings.timezone)
        return int(cutoff.timestamp())
    return int(slot_start) - PARK_CUTOFF_SECONDS


def deadlines_for(source_start: int, candidate_start: int) -> tuple[int, int]:
    """(дедлайн ответов игроков, дедлайн брони корта)."""
    cutoff = park_cutoff_for(candidate_start)
    players = min(
        int(source_start) - PLAYER_DEADLINE_LOCK_SECONDS,
        int(candidate_start) - PLAYER_DEADLINE_LOCK_SECONDS,
        cutoff - MIN_DECISION_SECONDS,
    )
    return int(players), int(cutoff)


def slot_allowed(slot_start: int, now: int, duration_min: int = 60) -> bool:
    """Рабочие часы Park (будни 08–22, выходные 07–22) и горизонт 31 день."""
    local = slot_local(slot_start)
    now_local = slot_local(now)
    days = (local.date() - now_local.date()).days
    if days < 0 or days > HORIZON_DAYS:
        return False
    open_hour = 8 if local.weekday() < 5 else 7
    start_minutes = local.hour * 60 + local.minute
    end_minutes = start_minutes + duration_min
    return start_minutes >= open_hour * 60 and end_minutes <= 22 * 60


def _counts(participants: list[Any]) -> tuple[int, int]:
    booked = sum(1 for p in participants if str(p["status"]) == "booked")
    waitlist = sum(1 for p in participants if str(p["status"]) == "waitlist")
    return booked, waitlist


def base_conditions_ok(training: Any, participants: list[Any], now: int) -> bool:
    """Заполненная группа 3+ мест, 60 минут, ровный час, Park, очередь 2+."""
    if training is None:
        return False
    if training["deleted_at"] is not None:
        return False
    if int(training["start_at"]) <= now:
        return False
    venue = (
        training["venue"] if "venue" in training.keys() else "park"  # noqa: SIM118 - sqlite3.Row
    ) or "park"
    if venue != "park":
        return False
    if int(training["duration_min"]) != 60:
        return False
    if int(training["start_at"]) % 3600 != 0:
        return False
    if int(training["capacity"]) < 3:
        return False
    booked, waitlist = _counts(participants)
    return booked == int(training["capacity"]) and waitlist >= 2


async def _park_courts(slot_start: int) -> list[int] | None:
    try:
        return await park_schedule.get_free_courts(slot_start, 60)
    except park_schedule.ParkUnavailable:
        logger.warning("Park Krasnodar недоступен при проверке слота %s", slot_start, exc_info=True)
        return None
    except Exception:  # защитный контур: любой сбой = молчим
        logger.exception("Неожиданная ошибка проверки кортов Park")
        return None


async def find_candidate(
    training: Any,
    participants: list[Any],
    now: int,
    *,
    get_courts: GetCourts | None = None,
    exclude_start: int | None = None,
) -> dict[str, Any] | None:
    """Первый подходящий слот: сначала +1 час, затем −1 час."""
    if not base_conditions_ok(training, participants, now):
        return None
    source_start = int(training["start_at"])
    for direction, shift in (("later", 3600), ("earlier", -3600)):
        candidate = source_start + shift
        if exclude_start is not None and candidate == exclude_start:
            continue
        if not slot_allowed(candidate, now):
            continue
        players_deadline, park_cutoff = deadlines_for(source_start, candidate)
        if now + MIN_DECISION_SECONDS > players_deadline:
            continue
        if await db.has_overlapping_training(candidate, candidate + 3600, exclude_id=int(training["id"])):
            continue
        courts: list[int] | None
        if get_courts is not None:
            courts = await get_courts(candidate, 60)
        else:
            courts = await _park_courts(candidate)
        if not courts:
            continue
        return {
            "direction": direction,
            "direction_label": "на час позже" if direction == "later" else "на час раньше",
            "start_at": candidate,
            "time": slot_local(candidate).strftime("%H:%M"),
            "duration_min": 60,
            "capacity": EXTRA_CAPACITY,
            "free_courts": list(courts),
            "court_available": True,
            "sqassit_free": True,
            "players_deadline_at": players_deadline,
            "park_cutoff_at": park_cutoff,
            "park_price_rub": PARK_PRICE_RUB,
            "park_name": PARK_NAME,
        }
    return None


async def evaluate_training(
    training: Any,
    participants: list[Any],
    now: int,
    *,
    get_courts: GetCourts | None = None,
    exclude_start: int | None = None,
) -> dict[str, Any] | None:
    return await find_candidate(
        training, participants, now, get_courts=get_courts, exclude_start=exclude_start
    )


def _waitlist(participants: list[Any]) -> list[Any]:
    return sorted(
        (p for p in participants if str(p["status"]) == "waitlist"),
        key=lambda p: (int(p["position"] or 0), int(p["created_at"] or 0), int(p["telegram_id"])),
    )


async def create_offer(
    source_training_id: int,
    actor_id: int,
    now: int,
    *,
    get_courts: GetCourts | None = None,
    exclude_start: int | None = None,
    allow_existing: bool = True,
) -> tuple[int | None, str, dict[str, Any] | None]:
    """Создаёт предложение (идемпотентно). Возвращает (offer_id, причина, кандидат)."""
    existing = await db.get_active_extra_offer(source_training_id)
    if existing is not None:
        if allow_existing:
            return int(existing["id"]), "existing", None
        return None, "active_exists", None
    training = await db.get_training(source_training_id)
    if training is None or training["deleted_at"] is not None:
        return None, "not_found", None
    participants = await db.get_participants_full(source_training_id)
    if not base_conditions_ok(training, participants, now):
        return None, "not_eligible", None
    candidate = await find_candidate(
        training, participants, now, get_courts=get_courts, exclude_start=exclude_start
    )
    if candidate is None:
        return None, "no_slot", None
    waitlist = _waitlist(participants)
    invites = [(int(p["telegram_id"]), int(p["position"] or index + 1))
               for index, p in enumerate(waitlist[:2])]
    offer_id = await db.create_extra_offer(
        source_training_id=source_training_id,
        coach_id=int(training["created_by"] or actor_id),
        direction=candidate["direction"],
        candidate_start_at=candidate["start_at"],
        players_deadline_at=candidate["players_deadline_at"],
        park_cutoff_at=candidate["park_cutoff_at"],
        free_courts=candidate["free_courts"],
        invites=invites,
        capacity=EXTRA_CAPACITY,
        price_rub=PARK_PRICE_RUB,
    )
    if offer_id is None:
        return None, "active_exists", None
    return offer_id, "created", candidate


async def respond_to_offer(
    offer_id: int,
    user_id: int,
    response: str,
    now: int,
    *,
    get_courts: GetCourts | None = None,
) -> tuple[bool, str, int | None]:
    """Ответ игрока; после второго «ready» перепроверяет корт и создаёт запасной оффер."""
    ok, status = await db.respond_extra_offer(offer_id, user_id, response)
    if not ok or status != "pending_coach":
        return ok, status, None
    offer = await db.get_extra_offer(offer_id)
    if offer is None:
        return False, "not_found", None
    courts: list[int] | None
    if get_courts is not None:
        courts = await get_courts(int(offer["candidate_start_at"]), 60)
    else:
        courts = await _park_courts(int(offer["candidate_start_at"]))
    if courts is None:
        return True, "pending_coach", None
    if courts:
        return True, "pending_coach", None
    await db.set_extra_offer_status(offer_id, "cancelled", cancel_reason="slot_taken")
    fallback_id, _, _ = await create_offer(
        int(offer["source_training_id"]),
        int(offer["coach_id"]),
        now,
        get_courts=get_courts,
        exclude_start=int(offer["candidate_start_at"]),
    )
    return True, "cancelled_slot_taken", fallback_id


async def slot_taken_offer(
    offer_id: int, now: int, *, get_courts: GetCourts | None = None
) -> tuple[bool, int | None]:
    """Тренер нажал «Корт уже заняли»: закрыть и попробовать запасной час."""
    offer = await db.get_extra_offer(offer_id)
    if offer is None:
        return False, None
    if offer["status"] not in {"collecting", "pending_coach"}:
        return False, None
    await db.set_extra_offer_status(offer_id, "cancelled", cancel_reason="slot_taken")
    fallback_id, _, _ = await create_offer(
        int(offer["source_training_id"]),
        int(offer["coach_id"]),
        now,
        get_courts=get_courts,
        exclude_start=int(offer["candidate_start_at"]),
    )
    return True, fallback_id


async def confirm_offer(
    offer_id: int,
    actor_id: int,
    *,
    court_number: int,
    court_booked: bool,
) -> tuple[bool, str, int | None]:
    if not court_booked:
        return False, "court_not_booked", None
    if court_number not in {1, 2, 3}:
        return False, "bad_court", None
    offer = await db.get_extra_offer(offer_id)
    if offer is None:
        return False, "not_found", None
    training = await db.get_training(int(offer["source_training_id"]))
    if training is None:
        return False, "not_found", None
    return await db.finalize_extra_offer(
        offer_id,
        actor_id=actor_id,
        court_number=court_number,
        training_title=training["training_type"] or training["title"],
        level=training["level"] or "",
    )


async def expire_offers(now: int) -> list[Any]:
    return await db.expire_extra_offers(now)
