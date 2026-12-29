"""Клиент расписания кортов Park Krasnodar (только чтение).

Используется для проверки «есть ли свободный корт» перед предложением
дополнительной тренировки. Любая сетевая/разборочная ошибка превращается в
``ParkUnavailable``: предложение тогда просто не создаётся (fail silent).
"""

# Страница /timetable отдаёт room_id сквош-кортов и CSRF-токен,
# а /timetable/get-schedules возвращает только свободные слоты.
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime
from http.cookiejar import CookieJar
from typing import Any
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

from .config import settings

logger = logging.getLogger(__name__)

# Актуальные UUID кортов Park Krasnodar (на случай смены вёрстки страницы).
PARK_COURTS: tuple[dict[str, Any], ...] = (
    {"number": 1, "room_id": "69084a18-b657-11ea-80b9-0050569b71ab"},
    {"number": 2, "room_id": "726e0056-b657-11ea-80b9-0050569b71ab"},
    {"number": 3, "room_id": "78db2286-b657-11ea-80b9-0050569b71ab"},
)
PARK_HTTP_TIMEOUT_SECONDS = 5.0
CACHE_TTL_SECONDS = 60
_cache: dict[tuple[int, int], tuple[float, list[int]]] = {}


class ParkUnavailable(Exception):
    """Не удалось получить расписание кортов — работаем молча."""


def clear_cache() -> None:
    _cache.clear()


def _parse_dt(value: Any) -> int | None:
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M"):
            try:
                moment = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=settings.timezone)
    return int(moment.timestamp())


def _extract_csrf(html_text: str) -> tuple[str, str]:
    """Возвращает (имя поля, токен) CSRF из meta-тегов Yii или скрытого input."""
    param = ""
    token = ""
    for tag in re.findall(r"<meta\b[^>]*>", html_text, re.IGNORECASE):
        name_match = re.search(r"""name\s*=\s*["']([^"']+)["']""", tag, re.IGNORECASE)
        content_match = re.search(r"""content\s*=\s*["']([^"']*)["']""", tag, re.IGNORECASE)
        if not name_match or not content_match:
            continue
        name = name_match.group(1)
        if name == "csrf-param":
            param = content_match.group(1)
        elif name == "csrf-token":
            token = content_match.group(1)
    if token:
        return param or "_csrf", token
    for tag in re.findall(r"<input\b[^>]*>", html_text, re.IGNORECASE):
        name_match = re.search(r"""name\s*=\s*["']([^"']+)["']""", tag, re.IGNORECASE)
        value_match = re.search(r"""value\s*=\s*["']([^"']*)["']""", tag, re.IGNORECASE)
        if name_match and value_match and name_match.group(1) in ("_csrf", "_token"):
            return name_match.group(1), value_match.group(1)
    return "", ""


def _extract_squash_rooms(html_text: str) -> list[dict[str, Any]]:
    """UUID сквош-кортов из выпадающего списка на странице расписания."""
    rooms: list[dict[str, Any]] = []
    for room_id, label in re.findall(
        r"""<option[^>]*value\s*=\s*["']([^"']+)["'][^>]*>(.*?)</option>""",
        html_text,
        re.IGNORECASE | re.DOTALL,
    ):
        text = re.sub(r"<[^>]+>", " ", label)
        match = re.search(r"сквош\s+корт\s*№\s*(\d+)", text, re.IGNORECASE)
        if match:
            rooms.append({"number": int(match.group(1)), "room_id": room_id})
    return sorted(rooms, key=lambda room: int(room["number"]))


def _extract_schedules(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        schedules = payload.get("schedules")
        if isinstance(schedules, list):
            return [item for item in schedules if isinstance(item, dict)]
        data = payload.get("data")
        if isinstance(data, dict) and isinstance(data.get("schedules"), list):
            return [item for item in data["schedules"] if isinstance(item, dict)]
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        return []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def slot_is_free(schedules: list[dict[str, Any]], start_at: int, end_at: int) -> bool:
    """Есть ли в списке слотов корта весь интервал [start_at, end_at)."""
    for item in schedules:
        start = _parse_dt(item.get("start") or item.get("start_at") or item.get("from"))
        end = _parse_dt(item.get("end") or item.get("end_at") or item.get("to"))
        if start is not None and end is not None and start <= start_at and end >= end_at:
            return True
    return False


def fetch_free_courts_sync(
    start_at: int,
    duration_min: int = 60,
    *,
    base_url: str | None = None,
    timeout: float = PARK_HTTP_TIMEOUT_SECONDS,
) -> list[int]:
    """Синхронный HTTP-запрос к расписанию Park; выбрасывает ParkUnavailable."""
    base = (base_url or settings.park_base_url or "").rstrip("/")
    if not base:
        raise ParkUnavailable("PARK_BASE_URL не задан")
    end_at = start_at + duration_min * 60
    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    try:
        with opener.open(Request(f"{base}/timetable", headers={"User-Agent": "SQASSIT/1.0"}), timeout=timeout) as resp:
            html_text = resp.read().decode("utf-8", "replace")
        csrf_param, csrf_token = _extract_csrf(html_text)
        rooms = _extract_squash_rooms(html_text) or list(PARK_COURTS)
        free: list[int] = []
        for court in rooms:
            form = {"room_id": str(court["room_id"])}
            headers = {
                "User-Agent": "SQASSIT/1.0",
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Referer": f"{base}/timetable",
            }
            if csrf_token:
                form[csrf_param or "_csrf"] = csrf_token
                headers["X-CSRF-Token"] = csrf_token
            request = Request(
                f"{base}/timetable/get-schedules",
                data=urlencode(form).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with opener.open(request, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw)
            except ValueError:
                raise ParkUnavailable("Park вернул не JSON")
            if not isinstance(payload, dict) or payload.get("success") is not True:
                raise ParkUnavailable("Park отклонил запрос расписания")
            if slot_is_free(_extract_schedules(payload), start_at, end_at):
                free.append(int(court["number"]))
        return free
    except ParkUnavailable:
        raise
    except Exception as exc:
        raise ParkUnavailable(str(exc)) from exc


async def get_free_courts(
    start_at: int, duration_min: int = 60, *, now: float | None = None
) -> list[int]:
    """Свободные корты на слот с кэшем 60 секунд; ошибка -> ParkUnavailable."""
    now = time.time() if now is None else float(now)
    key = (int(start_at), int(duration_min))
    cached = _cache.get(key)
    if cached is not None and now - cached[0] < CACHE_TTL_SECONDS:
        return list(cached[1])
    courts = await asyncio.to_thread(fetch_free_courts_sync, int(start_at), int(duration_min))
    _cache[key] = (now, list(courts))
    return courts
