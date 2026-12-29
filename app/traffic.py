"""Подсказка о дороге: кэш пробок Яндекс Карт и фоновый поллер.

Модуль намеренно fail-silent: без ключа, при ошибке API или устаревшем кэше
приложение просто не показывает строку о пробках.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from typing import Any, cast
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import database as db
from .config import (
    PARK_LAT,
    PARK_LON,
    PARK_NAME,
    TRAFFIC_DAILY_LIMIT,
    TRAFFIC_DISTRICTS,
    TRAFFIC_FRESH_SECONDS,
    settings,
)

logger = logging.getLogger(__name__)

DISTRICTS: dict[str, dict[str, Any]] = {
    str(item["id"]): dict(item) for item in TRAFFIC_DISTRICTS
}
LEVEL_ORDER = {"free": 0, "busy": 1, "jam": 2}
LEVEL_LABEL = {"free": "свободно", "busy": "пробки", "jam": "сильные пробки"}
LEVEL_TITLE = {"free": "Дороги свободны", "busy": "Заметные пробки", "jam": "Серьёзные пробки"}


class TrafficError(Exception):
    """Ошибка получения данных из API Яндекса."""


def round_up_5(minutes: float) -> int:
    """Время в пути округляем вверх до 5 минут: лучше назвать с запасом."""
    return max(5, int((float(minutes) + 4.999999) // 5) * 5)


def level_for(delay_minutes: float) -> str:
    """Уровень пробок по задержке относительно свободного времени."""
    if delay_minutes <= 5:
        return "free"
    if delay_minutes <= 15:
        return "busy"
    return "jam"


def map_url(district_id: str | None = None) -> str:
    """Ссылка «Открыть в Картах» на маршрут до клуба (или на точку клуба)."""
    park = f"{PARK_LAT},{PARK_LON}"
    if district_id and district_id in DISTRICTS:
        district = DISTRICTS[district_id]
        rtext = f"{district['lat']},{district['lon']}~{park}"
        return "https://yandex.ru/maps/?" + urlencode(
            {"rtext": rtext, "rtt": "auto", "mode": "routes"}
        )
    return "https://yandex.ru/maps/?" + urlencode({"ll": f"{PARK_LON},{PARK_LAT}", "z": "15"})


def _http_get_json(url: str, timeout: float = 5.0) -> dict[str, Any]:
    request = Request(url, headers={"User-Agent": "SQASSIT/1.0"})
    try:
        with urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # сеть/JSON/таймаут
        raise TrafficError(str(exc)) from exc


def _distance_matrix_url(
    api_key: str,
    *,
    origins: list[str],
    destinations: list[str],
    traffic: str,
) -> str:
    params = {
        "apikey": api_key,
        "origins": "|".join(origins),
        "destinations": "|".join(destinations),
        "mode": "driving",
    }
    if traffic == "disabled":
        params["traffic"] = "disabled"
    return "https://api.routing.yandex.net/v2/distancematrix?" + urlencode(params)


def parse_matrix_seconds(data: dict[str, Any], expected: int) -> list[float | None]:
    """Достаёт секунды из строк ответа матрицы; FAIL/битые строки -> None."""
    rows = data.get("rows") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return [None] * expected
    result: list[float | None] = []
    for index in range(expected):
        try:
            element = rows[index]["elements"][0]
            if element.get("status") != "OK":
                result.append(None)
                continue
            value = float(element["duration"]["value"])
            result.append(value if value > 0 else None)
        except (KeyError, IndexError, TypeError, ValueError):
            result.append(None)
    return result


def fetch_duration_minutes(
    api_key: str, *, traffic: str = "enabled", timeout: float = 5.0
) -> list[float | None]:
    """Один запрос матрицы расстояний: все районы -> Park Krasnodar."""
    origins = [f"{d['lat']},{d['lon']}" for d in TRAFFIC_DISTRICTS]
    destination = [f"{PARK_LAT},{PARK_LON}"]
    url = _distance_matrix_url(
        api_key, origins=origins, destinations=destination, traffic=traffic
    )
    data = _http_get_json(url, timeout=timeout)
    seconds = parse_matrix_seconds(data, len(origins))
    return [round(value / 60, 2) if value is not None else None for value in seconds]


def _today(now: int) -> str:
    return datetime.fromtimestamp(now, tz=settings.timezone).strftime("%Y-%m-%d")


async def _get_base(now: int, api_key: str, allow_fetch: bool) -> dict[str, float]:
    row = await db.get_traffic_base()
    if row is not None:
        try:
            payload = json.loads(row["payload"])
            age = now - int(row["updated_at"])
            if age < 29 * 86400 and isinstance(payload, dict) and payload:
                return {str(k): float(v) for k, v in payload.items() if v is not None}
        except (TypeError, ValueError):
            pass
    if not allow_fetch:
        return {}
    try:
        minutes = fetch_duration_minutes(api_key, traffic="disabled")
    except TrafficError:
        logger.warning("Не удалось получить базовое время пробок", exc_info=True)
        return {}
    await db.increment_traffic_daily(_today(now))
    base: dict[str, float] = {}
    for district, value in zip(TRAFFIC_DISTRICTS, minutes, strict=False):
        if value is not None:
            base[str(district["id"])] = float(value)
    if base:
        await db.save_traffic_base(base, now)
    return base


async def poll_traffic_once(now: int | None = None) -> bool:
    """Один цикл: текущие пробки -> traffic_cache. False при сбое/без ключа."""
    now = int(now if now is not None else time.time())
    api_key = settings.yandex_maps_api_key
    if not api_key:
        return False
    day = _today(now)
    if await db.traffic_daily_count(day) >= TRAFFIC_DAILY_LIMIT:
        return False
    base = await _get_base(now, api_key, allow_fetch=True)
    if not base:
        await db.save_traffic_cache(ok=False, payload={}, updated_at=now)
        return False
    if await db.traffic_daily_count(day) >= TRAFFIC_DAILY_LIMIT:
        return False
    try:
        live = fetch_duration_minutes(api_key, traffic="enabled")
    except TrafficError:
        logger.warning("Не удалось получить пробки", exc_info=True)
        await db.save_traffic_cache(ok=False, payload={}, updated_at=now)
        return False
    await db.increment_traffic_daily(day)
    routes: list[dict[str, Any]] = []
    for district, minutes in zip(TRAFFIC_DISTRICTS, live, strict=False):
        if minutes is None:
            continue
        did = str(district["id"])
        base_min = base.get(did)
        if base_min is None:
            base_min = float(cast(float, district["base_min"]))
        delay = float(minutes) - base_min
        level = level_for(delay)
        routes.append({
            "id": did,
            "title": district["title"],
            "raw_minutes": float(minutes),
            "base_min": float(base_min),
            "delay": round(delay, 1),
            "level": level,
        })
    if not routes:
        await db.save_traffic_cache(ok=False, payload={}, updated_at=now)
        return False
    await db.save_traffic_cache(
        ok=True,
        payload={"routes": routes, "worst_level": max(
            (r["level"] for r in routes), key=lambda level: LEVEL_ORDER[level]
        )},
        updated_at=now,
    )
    return True


def build_public_payload(
    routes: list[dict[str, Any]], updated_at: int
) -> dict[str, Any]:
    """Готовит ответ /api/traffic: округлённые минуты, уровни и ссылки."""
    items = []
    for district in TRAFFIC_DISTRICTS:
        did = str(district["id"])
        route = next((r for r in routes if r.get("id") == did), None)
        if route is None:
            continue
        minutes = round_up_5(route["raw_minutes"])
        level = route.get("level") or "free"
        items.append({
            "id": did,
            "title": route.get("title") or district["title"],
            "minutes": minutes,
            "raw_minutes": round(float(route["raw_minutes"]), 1),
            "base_min": float(route.get("base_min") or cast(float, district["base_min"])),
            "delay": route.get("delay", 0),
            "level": level,
            "level_label": LEVEL_LABEL[level],
            "level_title": LEVEL_TITLE[level],
            "map_url": map_url(did),
        })
    if not items:
        return {}
    worst = max(items, key=lambda r: LEVEL_ORDER[r["level"]])
    return {
        "available": True,
        "updated_at": updated_at,
        "source": "Яндекс Карты",
        "park_name": PARK_NAME,
        "park_map_url": map_url(None),
        "districts": items,
        "min_minutes": min(r["minutes"] for r in items),
        "max_minutes": max(r["minutes"] for r in items),
        "worst_level": worst["level"],
        "worst_level_label": worst["level_label"],
        "worst_level_title": worst["level_title"],
    }


async def get_traffic_payload(now: int | None = None) -> dict[str, Any]:
    """Только чтение кэша; устаревший/неуспешный кэш = пустой ответ."""
    now = int(now if now is not None else time.time())
    row = await db.get_traffic_cache()
    if row is None or not row["ok"]:
        return {}
    if now - int(row["updated_at"]) > TRAFFIC_FRESH_SECONDS:
        return {}
    try:
        payload = json.loads(row["payload"])
        routes = payload.get("routes") if isinstance(payload, dict) else None
        if not isinstance(routes, list):
            return {}
    except (TypeError, ValueError):
        return {}
    return build_public_payload(routes, int(row["updated_at"]))


async def traffic_loop(interval_seconds: int = 900) -> None:
    """Фоновый поллер пробок; ошибки не роняют приложение."""
    while True:
        try:
            await poll_traffic_once()
        except asyncio.CancelledError:
            logger.info("Планировщик пробок остановлен.")
            raise
        except Exception:
            logger.exception("Ошибка в планировщике пробок")
        await asyncio.sleep(interval_seconds)
