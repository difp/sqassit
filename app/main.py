"""
Точка входа приложения: FastAPI (HTTP/Web App API) + aiogram (Telegram-бот).

Один монолитный процесс обслуживает:
  * Telegram-бота (polling или webhook);
  * REST API Web App;
  * HTML-страницы (Jinja2 + собственный CSS).
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import html
import importlib
import json
import logging
import re
import secrets
import time
import weakref
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from urllib.parse import urlencode

import aiosqlite
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from . import aiogram_fast

aiogram_fast.install()

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import (
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    WebAppInfo,
)

from . import bot as bot_module
from . import database as db
from . import extra_offers, tournament_summary, traffic
from .avatars import (
    AVATAR_URL_TTL_SECONDS,
    AvatarCache,
    avatar_version,
    shrink_avatar,
    sniff_media_type,
)
from .config import (
    APP_VERSION,
    AUTH_SESSION_TTL_SECONDS,
    BOOKING_CANCEL_LOCK_MINUTES,
    DEFAULT_REMINDER_OFFSET_MINUTES,
    DEFAULT_TRAINING_DURATION_MINUTES,
    PARK_NAME,
    TRAFFIC_DISTRICTS,
    TRAINING_LEVELS,
    settings,
)
from .identity import animal_identity
from .rate_limit import RateLimiter
from .secure_auth import (
    InitDataError,
    issue_scoped_token,
    validate_init_data,
    verify_scoped_token,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("squash")

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
# Версия в URL критичного для авторизации telegram-web-app.js: семидневный
# кэш статики не должен оставлять у клиента старый скрипт после релиза.
templates.env.globals["asset_version"] = APP_VERSION


def _load_native():
    """Опциональный Rust-модуль горячих операций (ETag + gzip для HTML)."""
    try:
        return importlib.import_module("sqassit_native")
    except ImportError:
        return None


_native = _load_native()
# Кэш отрендеренных HTML-страниц: шаблоны статичны в рамках процесса,
# поэтому Jinja-рендер, SHA-256 и gzip считаем один раз, а не на каждый запрос.
_page_cache: dict[tuple[str, bool, str], tuple[bytes, str, bytes]] = {}


def _page_bundle(template_name: str) -> tuple[bytes, str, bytes]:
    key = (template_name, bool(settings.allow_dev_init_data), APP_VERSION)
    cached = _page_cache.get(key)
    if cached is None:
        html_body = templates.env.get_template(template_name).render(
            allow_dev_init_data=settings.allow_dev_init_data
        )
        body = html_body.encode("utf-8")
        if _native is not None:
            etag, compressed = _native.etag_and_gzip(body, 6)
        else:
            digest = hashlib.sha256(body).hexdigest()[:32]
            etag = f'"{digest}"'
            compressed = gzip.compress(body, compresslevel=6)
        cached = (body, etag, compressed)
        _page_cache[key] = cached
    return cached


def _html_page_response(request: Request, template_name: str) -> Response:
    """Отдаёт предсжатый HTML с ETag/304 без перерендера шаблона."""
    body, etag, compressed = _page_bundle(template_name)
    headers = {
        "ETag": etag,
        "Cache-Control": "no-cache",
        "Vary": "Accept-Encoding",
    }
    if _etag_matches(request.headers.get("if-none-match", ""), etag):
        return Response(status_code=304, headers=headers)
    if "gzip" in request.headers.get("accept-encoding", "").lower():
        headers["Content-Encoding"] = "gzip"
        return Response(
            content=compressed,
            media_type="text/html; charset=utf-8",
            headers=headers,
        )
    return Response(
        content=body,
        media_type="text/html; charset=utf-8",
        headers=headers,
    )

# Аватарки: диск-кэш создаётся в lifespan. Ограничение на размер одного файла,
# чтобы повреждённый/подменённый file_id не съел память.
_AVATAR_MAX_BYTES = 10 * 1024 * 1024


class _AvatarFileGone(Exception):
    """Telegram больше не знает этот file_id (фото удалено/устарело)."""


_bot_check_cache: tuple[float, bool] = (0.0, False)
_BOT_CHECK_TTL_SECONDS = 60
# Если прокси «подвис», get_me может ждать дефолтный таймаут aiogram (десятки
# секунд). Readiness-проверка должна отвечать быстро и не держать соединение.
_BOT_CHECK_TIMEOUT_SECONDS = 10
_background_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    """Фоновая задача с гашением ошибок и отменой при остановке приложения."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def _finished(done: asyncio.Task) -> None:
        _background_tasks.discard(done)
        with suppress(asyncio.CancelledError, Exception):
            done.exception()

    task.add_done_callback(_finished)

# Защита от спама/перебора. Лимиты подобраны для небольшого клуба.
_message_limiter = RateLimiter(20, 60)      # личные сообщения тренеру
_apply_limiter = RateLimiter(5, 300)        # заявки в тренеры
_booking_limiter = RateLimiter(60, 60)      # book/cancel
_match_create_limiter = RateLimiter(3, 600) # публикация матчей
_match_join_limiter = RateLimiter(30, 60)   # вход/выход из матчей
_feedback_limiter = RateLimiter(3, 600)     # баги и предложения


async def _bot_is_ready() -> bool:
    """Проверяет доступность Telegram Bot API с кэшем, чтобы не дёргать его зря."""
    global _bot_check_cache
    now = time.monotonic()
    cached_at, cached_ok = _bot_check_cache
    if cached_at and now - cached_at < _BOT_CHECK_TTL_SECONDS:
        return cached_ok
    try:
        me = await asyncio.wait_for(
            app.state.bot.get_me(), timeout=_BOT_CHECK_TIMEOUT_SECONDS
        )
        ok = me is not None
    except TimeoutError:
        logger.warning(
            "Проверка Telegram Bot API не уложилась в %s с",
            _BOT_CHECK_TIMEOUT_SECONDS,
        )
        ok = False
    except Exception:
        logger.warning("Проверка Telegram Bot API не прошла", exc_info=True)
        ok = False
    _bot_check_cache = (now, ok)
    return ok


def _avatar_store() -> AvatarCache:
    """Возвращает диск-кэш аватарок (создаёт лениво для тестов/скриптов)."""
    store = getattr(app.state, "avatar_cache", None)
    if not isinstance(store, AvatarCache):
        store = AvatarCache(settings.avatar_cache_dir)
        app.state.avatar_cache = store
    return store


# --------------------------------------------------------------------------- #
# Обработчики ошибок
# --------------------------------------------------------------------------- #

def error_json(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse(status_code=status, content={"ok": False, "error": message})


# --------------------------------------------------------------------------- #
# Аутентификация Web App
# --------------------------------------------------------------------------- #

def _telegram_user_from_init_data(init_data: str) -> dict[str, Any]:
    """
    Проверяет подпись initData и возвращает Telegram-пользователя.

    Здесь только криптография: без обращений к БД. Вызывающий код решает,
    нужно ли разрешать пользователя в БД (сессия может уже это сделать).
    """
    try:
        data = validate_init_data(init_data, settings.bot_token)
    except InitDataError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    tg_user = data["user"]
    try:
        int(tg_user["id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=401, detail="Некорректный telegram_id.") from exc
    return tg_user


async def _ensure_user(tg_user: dict[str, Any]) -> dict[str, Any]:
    """Создаёт/обновляет карточку по данным Telegram и подмешивает роли."""
    tg_id = int(tg_user["id"])
    is_owner = tg_id == settings.coach_telegram_id
    is_coach = is_owner or await db.is_coach_id(tg_id)
    username = tg_user.get("username")
    first_name = tg_user.get("first_name")

    # Пишем в БД только при реальном изменении профиля: иначе каждый GET
    # становится write-транзакцией (SQLite сериализует запись).
    row = await db.get_user(tg_id)
    if (
        row is None
        or row["username"] != username
        or row["first_name"] != first_name
        or bool(row["is_coach"]) != is_coach
    ):
        await db.upsert_user(
            telegram_id=tg_id,
            username=username,
            first_name=first_name,
            is_coach=is_coach,
        )
        row = await db.get_user(tg_id)
    if row is None:  # теоретически недостижимо
        raise HTTPException(status_code=500, detail="Профиль не найден.")
    user = dict(row)
    user["is_coach"] = is_coach  # источник истины — реестр тренеров
    user["is_owner"] = is_owner
    user["is_manager"] = is_owner or await db.is_manager_id(tg_id)
    return user


async def _authenticate(init_data: str) -> dict[str, Any]:
    """Проверяет подпись initData и возвращает карточку игрока из БД."""
    return await _ensure_user(_telegram_user_from_init_data(init_data))


async def _apply_telegram_profile(
    user: dict[str, Any], tg_user: dict[str, Any]
) -> dict[str, Any]:
    """
    Обновляет имя/username в уже авторизованной сессии.

    Без этого после первого входа профиль «замерзал» до истечения сессии:
    смена имени или @username в Telegram не попадала в CRM и модерацию.
    """
    username = tg_user.get("username")
    first_name = tg_user.get("first_name")
    if user.get("username") == username and user.get("first_name") == first_name:
        return user
    await db.upsert_user(
        telegram_id=int(user["telegram_id"]),
        username=username,
        first_name=first_name,
        is_coach=bool(user.get("is_coach")),
    )
    user["username"] = username
    user["first_name"] = first_name
    return user


def _session_token_hash(token: str) -> str:
    """В БД храним только хэш: утечка базы не даёт готовых bearer-токенов."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def _session_user(token: str) -> dict[str, Any] | None:
    """
    Возвращает пользователя по серверной сессии или None.

    Сессия читается одним JOIN-запросом вместе с ролью тренера, а её срок
    продлевается скользяще: активный пользователь не теряет доступ через
    7 дней и ему не нужно заново открывать мини-приложение из бота.
    """
    token = (token or "").strip()
    if not token or len(token) > 200:
        return None
    token_hash = _session_token_hash(token)
    row = await db.get_auth_session(token_hash)
    if row is None:
        return None
    tg_id = int(row["telegram_id"])

    now = int(time.time())
    if int(row["expires_at"]) - now < AUTH_SESSION_TTL_SECONDS // 2:
        await db.extend_auth_session(token_hash, now + AUTH_SESSION_TTL_SECONDS)

    user = dict(row)
    user.pop("expires_at", None)
    user.pop("coach_registered", None)
    user.pop("coach_is_manager", None)
    is_owner = tg_id == settings.coach_telegram_id
    user["is_coach"] = is_owner or bool(row["coach_registered"])
    user["is_owner"] = is_owner
    user["is_manager"] = is_owner or bool(row["coach_is_manager"])
    return user


async def _issue_session(response: Response, telegram_id: int) -> None:
    """Выдаёт клиенту новый непрозрачный токен сессии (только по заголовку)."""
    token = secrets.token_urlsafe(32)
    await db.create_auth_session(
        _session_token_hash(token),
        telegram_id,
        int(time.time()) + AUTH_SESSION_TTL_SECONDS,
    )
    response.headers["X-Session-Token"] = token


async def current_user(
    request: Request,
    response: Response,
    x_init_data: Annotated[str, Header(alias="X-Init-Data")] = "",
    x_session_token: Annotated[str, Header(alias="X-Session-Token")] = "",
) -> dict[str, Any]:
    """
    Авторизация API: серверная сессия или initData.

    ``initData`` живёт 24 часа и не обновляется в уже открытом WebView.
    Поэтому на bootstrap-запросе ``/api/me`` выдаём непрозрачный токен на
    7 дней; клиент хранит его в sessionStorage и присылает в заголовке.

    Порядок проверок важен для скорости: при живом токене сессии полный
    профиль читается одним запросом, а initData проверяется только ради
    свежего имени/username и защиты от смены аккаунта в том же WebView.
    """
    tg_user: dict[str, Any] | None = None
    init_error: HTTPException | None = None
    if x_init_data:
        try:
            tg_user = _telegram_user_from_init_data(x_init_data)
        except HTTPException as exc:
            init_error = exc

    user = await _session_user(x_session_token) if x_session_token else None
    issued_from_init = False

    if tg_user is not None:
        tg_id = int(tg_user["id"])
        if user is None or int(user["telegram_id"]) != tg_id:
            # Нет сессии или в том же WebView открыт другой Telegram-аккаунт:
            # свежий initData главнее сохранённого токена.
            user = await _ensure_user(tg_user)
            issued_from_init = True
        else:
            user = await _apply_telegram_profile(user, tg_user)

    if user is None:
        if init_error is not None:
            # Причина важна для диагностики: просроченная initData, неверная
            # подпись и пустой заголовок лечатся по-разному. Саму строку
            # initData не логируем — это bearer-токен.
            logger.warning("initData отклонена: %s", init_error.detail)
            raise init_error
        raise HTTPException(status_code=401, detail="Требуется авторизация.")

    # Токен выдаём только на bootstrap /api/me: остальные параллельные
    # запросы при открытии приложения ещё не успели его получить.
    if issued_from_init and request.url.path == "/api/me":
        await _issue_session(response, int(user["telegram_id"]))
    return user


def _avatar_url(
    telegram_id: int, *, real: bool = False, file_id: str | None = None
) -> str:
    """
    Возвращает URL аватарки с узким токеном и версией.

    ``real=True`` — только для ответов самому пользователю и тренерам:
    такой токен обходит режим «животное». Публичные карточки используют
    обычный токен, который уважает настройку приватности.

    ``file_id`` превращается в версию: при смене фото URL меняется сам,
    а всё остальное время остаётся одинаковым и кэшируется браузером.
    """
    kind = "avatar_real" if real else "avatar"
    token = issue_scoped_token(
        settings.bot_token,
        kind,
        telegram_id,
        telegram_id,
        ttl_seconds=AVATAR_URL_TTL_SECONDS,
    )
    version = avatar_version(settings.bot_token, telegram_id, file_id)
    query = urlencode({"token": token})
    return f"/api/avatar/{telegram_id}/{version}?{query}"


def _row_file_id(row: Any) -> str | None:
    """file_id аватарки из строки БД; в урезанных dict колонки может не быть."""
    # keys() нужен именно для aiosqlite.Row: `in row` проверяет значения.
    return row["avatar_file_id"] if "avatar_file_id" in row.keys() else None  # noqa: SIM118


async def require_coach(user: Annotated[dict, Depends(current_user)]) -> dict:
    """Зависимость для эндпоинтов, доступных только тренеру."""
    if not user.get("is_coach"):
        raise HTTPException(status_code=403, detail="Доступ только для тренера.")
    return user


async def require_owner(user: Annotated[dict, Depends(current_user)]) -> dict:
    """Зависимость для эндпоинтов управления тренерами (только владелец)."""
    if not user.get("is_owner"):
        raise HTTPException(status_code=403, detail="Доступ только для владельца.")
    return user


async def require_manager(user: Annotated[dict, Depends(current_user)]) -> dict:
    """Владелец или тренер с правами менеджера (заявки, реестр)."""
    if not user.get("is_manager"):
        raise HTTPException(status_code=403, detail="Недостаточно прав.")
    return user


# --------------------------------------------------------------------------- #
# Сериализация
# --------------------------------------------------------------------------- #

def _local_time(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, tz=settings.timezone)


def _row_status(row: Any, default: str = "booked") -> str:
    """Статус участника с совместимостью со старыми/тестовыми строками."""
    try:
        return str(row["status"] or default)
    except (KeyError, IndexError, TypeError):
        return default


def _row_value(row: Any, key: str, default: Any = "") -> Any:
    """Поле sqlite Row/dict; отсутствующее или NULL значение даёт default."""
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value


def serialize_training(
    row: aiosqlite.Row, *, viewer_id: int | None = None
) -> dict[str, Any]:
    start = _local_time(row["start_at"])
    keys = set(row.keys())
    data: dict[str, Any] = {
        "id": row["id"],
        "title": row["title"],
        "type": row["training_type"],
        "start_at": row["start_at"],
        "date": start.strftime("%Y-%m-%d"),
        "time": start.strftime("%H:%M"),
        "datetime_local": start.strftime("%d.%m.%Y %H:%M"),
        "duration_min": row["duration_min"],
        "capacity": row["capacity"],
        "level": row["level"] if "level" in keys else "",
        "booked_count": row["booked_count"] if "booked_count" in keys else 0,
        "waitlist_count": row["waitlist_count"] if "waitlist_count" in keys else 0,
        "tournament_started": bool(row["tournament_started"]) if "tournament_started" in keys else False,
        "reminder_enabled": bool(row["reminder_enabled"]),
        "reminder_offset_min": row["reminder_offset_min"],
        "deleted": bool(row["deleted_at"]) if "deleted_at" in keys else False,
        "can_self_cancel": True,
        "is_booked": False,
        "is_waitlisted": False,
        "is_pending": False,
        "venue": (_row_value(row, "venue", "park") or "park"),
        "court_number": _row_value(row, "court_number", None),
        "source_offer_id": _row_value(row, "source_offer_id", None),
        "cancel_reason": _row_value(row, "cancel_reason", ""),
    }
    seconds_left = row["start_at"] - int(time.time())
    data["is_past"] = seconds_left <= 0
    data["seconds_left"] = seconds_left
    data["cancel_lock_minutes"] = BOOKING_CANCEL_LOCK_MINUTES
    # Правило: самостоятельная отмена разрешена только если до старта >= 4.5 ч.
    data["can_self_cancel"] = seconds_left >= BOOKING_CANCEL_LOCK_MINUTES * 60
    if viewer_id is not None:
        # Токен для скачивания .ics: обычная ссылка не может передать заголовок.
        data["ics_token"] = issue_scoped_token(
            settings.bot_token, "ics", row["id"], viewer_id, ttl_seconds=86400
        )
    return data


def participant_identity(row: aiosqlite.Row) -> dict[str, Any]:
    """
    Имя/аватар для списка участников.

    В режиме «животное» реальные имя и фото не показываются ни игрокам,
    ни тренеру: тренер тоже видит стабильное вымышленное животное.
    """
    if row["display_mode"] == "animal":
        animal = animal_identity(row["telegram_id"])
        return {
            "first_name": animal["name"],
            "avatar_url": "",
            "avatar_emoji": animal["emoji"],
            "anonymous": True,
            "profile_token": issue_scoped_token(
                settings.bot_token, "profile", 0, row["telegram_id"], ttl_seconds=86400
            ),
        }
    return {
        "first_name": row["first_name"] or "Игрок",
        "avatar_url": _avatar_url(
            row["telegram_id"], file_id=_row_file_id(row)
        ),
        "avatar_emoji": "",
        "anonymous": False,
        "profile_token": issue_scoped_token(
            settings.bot_token, "profile", 0, row["telegram_id"], ttl_seconds=86400
        ),
    }


def username_for_viewer(row: Any, *, coach_view: bool = False) -> str | None:
    """
    @username в ответах API.

    Согласие «Показывать @username» касается других игроков. Тренер видит
    username всегда — в том числе в режиме «животное»: иначе человека
    не найти для модерации, передачи занятия или ответа в чате.
    """
    if not row["username"]:
        return None
    if coach_view or row["show_username"]:
        return row["username"]
    return None


def _short_name(first_name: str | None) -> str:
    """Короткое имя для чужих глаз: «Марина Л.», для одного слова — как есть."""
    parts = (first_name or "").split()
    if not parts:
        return "Игрок"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[1][0].upper()}."


def serialize_participant(row: aiosqlite.Row) -> dict[str, Any]:
    """Участник для «социальной сетки» — без username и telegram_id."""
    data = participant_identity(row)
    data["status"] = row["status"]
    data["short_name"] = _short_name(data.get("first_name"))
    return data


def _player_participant(row: aiosqlite.Row, viewer_id: int) -> dict[str, Any]:
    """Участник глазами игрока: имя, аватар, статус; без служебных полей."""
    data = serialize_participant(row)
    data["is_me"] = int(row["telegram_id"]) == int(viewer_id)
    return data


def serialize_match(
    row: aiosqlite.Row,
    participants: list[aiosqlite.Row],
    creator_row: aiosqlite.Row | None,
    viewer_id: int,
    is_coauthor: bool = False,
) -> dict[str, Any]:
    """Публичная карточка матча без Telegram ID участников."""
    start = _local_time(row["start_at"])
    booked = [p for p in participants if _row_status(p) == "booked"]
    pending = [p for p in participants if _row_status(p) == "pending"]
    participant_data = [
        {
            **participant_identity(p),
            "joined_at": p["created_at"],
            "is_organizer": p["telegram_id"] == row["created_by"],
        }
        for p in booked
    ]
    return {
        "id": row["id"],
        "title": row["title"],
        "description": row["description"] or "",
        "location": row["location"] or "",
        "start_at": row["start_at"],
        "date": start.strftime("%Y-%m-%d"),
        "time": start.strftime("%H:%M"),
        "datetime_local": start.strftime("%d.%m.%Y %H:%M"),
        "duration_min": row["duration_min"],
        "max_players": row["max_players"],
        "players_count": int(row["players_count"] or 0),
        "level": row["level"] or "",
        "is_joined": any(p["telegram_id"] == viewer_id for p in booked),
        "is_pending": any(p["telegram_id"] == viewer_id for p in pending),
        "is_waitlisted": any(p["telegram_id"] == viewer_id and _row_status(p) == "waitlist" for p in participants),
        "is_creator": row["created_by"] == viewer_id,
        "is_coauthor": is_coauthor,
        "can_manage": row["created_by"] == viewer_id or is_coauthor,
        "pending_count": len(pending),
        "pending_requests": (
            [
                {
                    **participant_identity(p),
                    "telegram_id": p["telegram_id"],
                    "joined_at": p["created_at"],
                }
                for p in pending
            ]
            if row["created_by"] == viewer_id or is_coauthor
            else []
        ),
        "creator": participant_identity(creator_row) if creator_row else None,
        "participants": participant_data,
    }


def serialize_coach(row: aiosqlite.Row | None) -> dict[str, Any] | None:
    """Публичный профиль тренера для карточки тренировки (без username)."""
    if row is None:
        return None
    return {
        "telegram_id": row["telegram_id"],
        "first_name": row["first_name"] or "Тренер",
        "avatar_url": _avatar_url(
            row["telegram_id"], real=True, file_id=_row_file_id(row)
        ),
        "bio": row["bio"] or "",
    }


def sanitize_bio(value: str) -> str:
    """Обрезает текст профиля (био тренера или «о себе» игрока)."""
    return (value or "").strip()[:450]


def _serialize_coach_participant(row: aiosqlite.Row) -> dict[str, Any]:
    """Участник занятия для панели тренера (включая служебные поля)."""
    return {
        **participant_identity(row),
        "telegram_id": row["telegram_id"],
        "username": username_for_viewer(row, coach_view=True),
        "username_visible": bool(row["show_username"]),
        "about": row["about"] or "",
        "status": row["status"],
        "needs_approval": bool(row["needs_approval"]),
        "skill_level": row["skill_level"] or "",
    }


def _is_tomorrow(start_at: int, now: int | None = None) -> bool:
    now = int(now if now is not None else time.time())
    local_now = _local_time(now)
    local_start = _local_time(int(start_at))
    return local_start.date() == (local_now.date() + timedelta(days=1))


def _training_card(
    row: aiosqlite.Row,
    participants: list[aiosqlite.Row],
    my_status: str | None,
    viewer_id: int,
    coach_row: aiosqlite.Row | None,
    viewer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Карточка занятия для игрока (расписание и точечные ответы book/cancel)."""
    item = serialize_training(row, viewer_id=viewer_id)
    item["coach"] = serialize_coach(coach_row)
    item["tournament_started"] = bool(_row_value(row, "tournament_started", False))
    item["participants"] = [
        _player_participant(p, viewer_id)
        for p in participants
        if _row_status(p) == "booked"
    ]
    item["waitlist"] = [
        _player_participant(p, viewer_id)
        for p in participants
        if _row_status(p) == "waitlist"
    ]
    item["waitlist_count"] = len(item["waitlist"])
    item["free_spots"] = max(0, int(row["capacity"]) - int(row["booked_count"] or 0))
    if my_status == "booked":
        item["is_booked"] = True
    elif my_status == "waitlist":
        item["is_waitlisted"] = True
    elif my_status == "pending":
        item["is_pending"] = True
    notify_ok = True
    if viewer is not None:
        notify_ok = bool(
            viewer.get("notifications_enabled", 1)
            and viewer.get("notify_trainings", 1)
            and viewer.get("notify_day_before", 1)
        )
    item["can_invite"] = bool(
        item["is_booked"]
        and notify_ok
        and int(row["capacity"]) >= 3
        and int(item["free_spots"]) >= 1
        and _is_tomorrow(int(row["start_at"]))
    )
    return item


async def _single_training_card(training_id: int, viewer_id: int) -> dict[str, Any]:
    """Актуальная карточка занятия после записи/отмены — без перезагрузки всего расписания."""
    row = await db.get_training_with_count(training_id)
    assert row is not None
    participants_by_training = await db.get_participants_for_trainings([training_id])
    booking = await db.get_booking(training_id, viewer_id)
    creator = row["created_by"]
    coach_row = await db.get_user(creator) if creator is not None else None
    viewer_row = await db.get_user(viewer_id)
    my_status = booking["status"] if booking is not None else None
    card = _training_card(
        row,
        participants_by_training.get(training_id, []),
        my_status,
        viewer_id,
        coach_row,
        dict(viewer_row) if viewer_row is not None else None,
    )
    extra = await build_extra_view(
        row,
        await db.get_participants_full(training_id),
        int(time.time()),
        viewer_id=viewer_id,
    )
    if extra:
        card["extra"] = extra
    return card


def _coach_training_item(
    row: aiosqlite.Row,
    coach_id: int,
    participants: list[aiosqlite.Row],
    coauthor_ids: set[int],
) -> dict[str, Any]:
    """Карточка занятия для панели тренера (список и точечные ответы)."""
    item = serialize_training(row, viewer_id=coach_id)
    item["is_owner"] = row["created_by"] == coach_id
    item["can_manage"] = row["created_by"] == coach_id or row["id"] in coauthor_ids
    item["pending_count"] = sum(
        1 for p in participants if _row_status(p) == "pending"
    )
    item["waitlist_count"] = sum(
        1 for p in participants if _row_status(p) == "waitlist"
    )
    # Участники уже загружены одним запросом: фронтенд не делает
    # отдельный запрос на каждую раскрытую карточку.
    item["participants"] = [_serialize_coach_participant(p) for p in participants]
    return item


async def _coach_training_snapshot(
    training_id: int, coach_id: int
) -> dict[str, Any]:
    """Актуальная карточка занятия после действия тренера с участником."""
    row = await db.get_training_with_count(training_id)
    assert row is not None
    participants = await db.get_participants_full(training_id)
    coauthor_ids = await db.list_coauthor_event_ids(
        "training", coach_id, [training_id]
    )
    item = _coach_training_item(row, coach_id, participants, coauthor_ids)
    extra = await build_extra_view(
        row, participants, int(time.time()),
        viewer_id=coach_id, coach_view=True,
    )
    if extra:
        item["extra"] = extra
    return item


def _waitlist_rows(participants: list[aiosqlite.Row]) -> list[aiosqlite.Row]:
    return sorted(
        (p for p in participants if _row_status(p) == "waitlist"),
        key=lambda p: (
            int(_row_value(p, "position", 0) or 0),
            int(_row_value(p, "created_at", 0) or 0),
            int(p["telegram_id"]),
        ),
    )


def _invite_public(
    row: aiosqlite.Row | dict[str, Any], viewer_id: int
) -> dict[str, Any]:
    ident = participant_identity(cast(aiosqlite.Row, row))
    user_id = int(_row_value(row, "user_id", row["telegram_id"]))
    return {
        "first_name": ident["first_name"],
        "short_name": _short_name(ident["first_name"]),
        "avatar_url": ident["avatar_url"],
        "avatar_emoji": ident["avatar_emoji"],
        "anonymous": ident["anonymous"],
        "is_me": user_id == viewer_id,
        "queue_position": int(_row_value(row, "queue_position", 0) or 0),
        "response": str(_row_value(row, "response", "pending")),
    }


def _offer_public(
    offer: aiosqlite.Row,
    invites: list[aiosqlite.Row],
    participants: list[aiosqlite.Row],
    training: aiosqlite.Row,
    *,
    viewer_id: int,
    coach_view: bool,
) -> dict[str, Any]:
    """Карточка предложения без цены корта и без контактов игроков."""
    try:
        free_courts = json.loads(offer["park_free_courts"] or "[]")
        if not isinstance(free_courts, list):
            free_courts = []
    except (TypeError, ValueError):
        free_courts = []
    invite_ids = {int(r["user_id"]) for r in invites}
    remaining = [
        {
            "first_name": participant_identity(p)["first_name"],
            "short_name": _short_name(participant_identity(p)["first_name"]),
        }
        for p in _waitlist_rows(participants)
        if int(p["telegram_id"]) not in invite_ids
    ]
    my_invite = next(
        (r for r in invites if int(r["user_id"]) == int(viewer_id)), None
    )
    partner_invite = next(
        (r for r in invites if int(r["user_id"]) != int(viewer_id)), None
    )
    status = str(offer["status"])
    active = status in {"collecting", "pending_coach"}
    court_available = bool(free_courts) or status in {"pending_coach", "created"}
    result: dict[str, Any] = {
        "id": offer["id"],
        "training_id": offer["source_training_id"],
        "status": status,
        "direction": offer["direction"],
        "direction_label": "на час позже" if offer["direction"] == "later" else "на час раньше",
        "start_at": offer["candidate_start_at"],
        "time": _local_time(int(offer["candidate_start_at"])).strftime("%H:%M"),
        "date": _local_time(int(offer["candidate_start_at"])).strftime("%Y-%m-%d"),
        "duration_min": int(offer["duration_min"]),
        "capacity": int(offer["capacity"]),
        "level": training["level"] or "",
        "training_type": training["training_type"] or training["title"],
        "players_deadline_at": int(offer["players_deadline_at"]),
        "park_cutoff_at": int(offer["park_cutoff_at"]),
        "coach_deadline_at": int(offer["park_cutoff_at"]),
        "court_available": court_available,
        "sqassit_free": True,
        "park_name": PARK_NAME,
        "invited": [_invite_public(r, viewer_id) for r in invites],
        "remaining_waitlist": remaining,
        "my_response": str(my_invite["response"]) if my_invite is not None else None,
        "partner_response": (
            str(partner_invite["response"]) if partner_invite is not None else None
        ),
        "created_training_id": offer["created_training_id"],
        "booked_court": offer["booked_court"],
        "cancel_reason": offer["cancel_reason"] or "",
        "dismissed": bool(
            my_invite is not None and _row_value(my_invite, "dismissed_at", None)
        ),
        "active": active,
    }
    if coach_view:
        result["free_courts"] = [int(c) for c in free_courts if isinstance(c, int)]
        result["park_url"] = settings.park_base_url.rstrip("/") + "/timetable"
    return result


def _candidate_public(
    training: aiosqlite.Row,
    candidate: dict[str, Any],
    participants: list[aiosqlite.Row],
    *,
    viewer_id: int,
    coach_view: bool,
) -> dict[str, Any]:
    waitlist = _waitlist_rows(participants)
    invited_rows = waitlist[:2]
    rest = waitlist[2:]
    data: dict[str, Any] = {
        "training_id": training["id"],
        "direction": candidate["direction"],
        "direction_label": candidate["direction_label"],
        "start_at": candidate["start_at"],
        "time": candidate["time"],
        "date": _local_time(int(candidate["start_at"])).strftime("%Y-%m-%d"),
        "duration_min": 60,
        "capacity": 3,
        "level": training["level"] or "",
        "training_type": training["training_type"] or training["title"],
        "players_deadline_at": candidate["players_deadline_at"],
        "park_cutoff_at": candidate["park_cutoff_at"],
        "coach_deadline_at": candidate["park_cutoff_at"],
        "court_available": True,
        "sqassit_free": True,
        "park_name": PARK_NAME,
        "invited": [
            {
                **_invite_public(
                    {**dict(p), "queue_position": _row_value(p, "position", 0) or 0,
                     "response": "pending", "user_id": p["telegram_id"]},
                    viewer_id,
                )
            }
            for p in invited_rows
        ],
        "remaining_waitlist": [
            {
                "first_name": participant_identity(p)["first_name"],
                "short_name": _short_name(participant_identity(p)["first_name"]),
            }
            for p in rest
        ],
    }
    if coach_view:
        data["free_courts"] = list(candidate.get("free_courts") or [])
        data["park_url"] = settings.park_base_url.rstrip("/") + "/timetable"
    return data


async def build_extra_view(
    training: aiosqlite.Row,
    participants: list[aiosqlite.Row],
    now: int,
    *,
    viewer_id: int,
    coach_view: bool = False,
) -> dict[str, Any] | None:
    """Блок дополнительной тренировки для карточки занятия."""
    training_id = int(training["id"])
    latest = await db.get_latest_extra_offer(training_id)
    active_offer = (
        latest
        if latest is not None
        and str(latest["status"]) in {"collecting", "pending_coach"}
        else None
    )
    latest_invites = (
        await db.list_extra_invites(int(latest["id"])) if latest is not None else []
    )
    invited_ids = {int(r["user_id"]) for r in latest_invites}
    if not coach_view and active_offer is not None and int(viewer_id) not in invited_ids:
        return None
    visible_latest = None
    if latest is not None and (
        active_offer is not None
        or (
            (
                str(latest["status"]) == "created"
                or int(latest["updated_at"]) >= now - 7 * 86400
            )
            and (coach_view or int(viewer_id) in invited_ids)
        )
    ):
        visible_latest = latest
    base_ok = extra_offers.base_conditions_ok(training, participants, now)
    waitlist = _waitlist_rows(participants)
    candidate = None
    if base_ok and active_offer is None:
        invited_candidate_ids = {int(p["telegram_id"]) for p in waitlist[:2]}
        if coach_view or int(viewer_id) in invited_candidate_ids:
            candidate = await extra_offers.find_candidate(training, participants, now)
    if visible_latest is None and candidate is None:
        return None
    result: dict[str, Any] = {
        "available": bool(active_offer is not None or candidate is not None),
        "training_id": training_id,
        "level": training["level"] or "",
        "training_type": training["training_type"] or training["title"],
        "offer": None,
        "candidate": None,
    }
    if visible_latest is not None:
        result["offer"] = _offer_public(
            visible_latest,
            latest_invites,
            participants,
            training,
            viewer_id=viewer_id,
            coach_view=coach_view,
        )
    if candidate is not None:
        result["candidate"] = _candidate_public(
            training,
            candidate,
            participants,
            viewer_id=viewer_id,
            coach_view=coach_view,
        )
    return result


async def _match_snapshot(match_id: int, viewer_id: int) -> dict[str, Any]:
    """Актуальная карточка матча для точечного обновления на клиенте."""
    row = await db.get_match(match_id)
    assert row is not None
    players = await db.get_match_players(match_id)
    creator = await db.get_user(row["created_by"]) if row["created_by"] is not None else None
    coauthor_ids = await db.list_coauthor_event_ids("match", viewer_id, [match_id])
    return serialize_match(
        row, players, creator, viewer_id, match_id in coauthor_ids
    )


async def _peer_coach_info(peer_id: int) -> dict[str, Any]:
    """Имя и аватар тренера для заголовка личного чата."""
    row = await db.get_user(peer_id)
    if row is None:
        return {"telegram_id": peer_id, "first_name": "Тренер", "avatar_url": ""}
    return {
        "telegram_id": peer_id,
        "first_name": row["first_name"] or "Тренер",
        "avatar_url": _avatar_url(peer_id, real=True, file_id=_row_file_id(row)),
    }


def _peer_player_info(row: aiosqlite.Row) -> dict[str, Any]:
    """Игрок глазами тренера: анонимный режим уже учтён в participant_identity."""
    return {"telegram_id": row["telegram_id"], **participant_identity(row)}


def normalize_phone(value: str) -> str:
    """Оставляет цифры и ведущий плюс; проверяет длину номера."""
    raw = (value or "").strip()
    cleaned = re.sub(r"[^\d+]", "", raw)
    plus = cleaned.startswith("+")
    digits = cleaned[1:] if plus else cleaned
    if not digits.isdigit() or not 10 <= len(digits) <= 15:
        raise ValueError("Введите телефон из 10–15 цифр.")
    return ("+" if plus else "") + digits


def _phone_required_for_new_events() -> bool:
    moment = settings.phone_required_from
    return moment is not None and datetime.now(tz=settings.timezone) >= moment


def _escape_ics(value: str) -> str:
    """Экранирование спецсимволов по RFC 5545."""
    return (
        (value or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def _fold_ics_line(line: str, limit: int = 75) -> str:
    """Складывает длинную строку iCalendar по RFC 5545 (75 октетов)."""
    if len(line.encode("utf-8")) <= limit:
        return line
    parts: list[str] = []
    current: list[str] = []
    current_len = 0
    for char in line:
        char_len = len(char.encode("utf-8"))
        max_len = limit if not parts else limit - 1  # continuation starts with space
        if current and current_len + char_len > max_len:
            parts.append("".join(current))
            current = [char]
            current_len = char_len
        else:
            current.append(char)
            current_len += char_len
    if current:
        parts.append("".join(current))
    return "\r\n ".join(parts)


def build_ics(training: aiosqlite.Row) -> str:
    """Формирует iCalendar-файл (RFC 5545) для добавления в календарь."""
    start = datetime.fromtimestamp(training["start_at"], tz=UTC)
    end = start + timedelta(minutes=training["duration_min"])
    stamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    fmt = lambda d: d.strftime("%Y%m%dT%H%M%SZ")

    summary = _escape_ics(training["training_type"] or "Сквош-тренировка")
    keys = set(training.keys())
    booked_count = training["booked_count"] if "booked_count" in keys else 0
    description = _escape_ics(
        f"Сквош-тренировка · {training['duration_min']} мин · записано "
        f"{booked_count} из {training['capacity']}"
    )

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//SquashBot//RU",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:squash-training-{training['id']}@squashbot",
        f"DTSTAMP:{stamp}",
        f"DTSTART:{fmt(start)}",
        f"DTEND:{fmt(end)}",
        f"SUMMARY:{summary}",
        f"DESCRIPTION:{description}",
        # Напоминание за 30 минут средствами календаря.
        "BEGIN:VALARM",
        "TRIGGER:-PT30M",
        "ACTION:DISPLAY",
        f"DESCRIPTION:{summary}",
        "END:VALARM",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "".join(f"{_fold_ics_line(line)}\r\n" for line in lines)


# --------------------------------------------------------------------------- #
# Модели запросов
# --------------------------------------------------------------------------- #

class TrainingIn(BaseModel):
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    time: str = Field(pattern=r"^\d{2}:\d{2}$")
    training_type: str = Field(default="Тренировка", min_length=1, max_length=100)
    capacity: int = Field(default=4, ge=1, le=100)
    duration_min: int = Field(default=DEFAULT_TRAINING_DURATION_MINUTES, ge=15, le=600)
    level: str = Field(default="", max_length=60)
    reminder_enabled: bool = True
    reminder_offset_min: int = Field(default=DEFAULT_REMINDER_OFFSET_MINUTES, ge=0, le=2880)
    venue: Literal["park", "avaks"] = "park"
    force: bool = False  # подтверждение при возможном дубле


class TournamentFinishIn(BaseModel):
    revision: int = Field(ge=0)


class TournamentStateIn(BaseModel):
    revision: int = Field(ge=0)
    state: dict[str, Any]


class TrainingEditIn(BaseModel):
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    time: str = Field(pattern=r"^\d{2}:\d{2}$")
    training_type: str = Field(min_length=1, max_length=100)
    # Необязательные поля: старые клиенты присылают только название/дату/время.
    capacity: int | None = Field(default=None, ge=1, le=100)
    duration_min: int | None = Field(default=None, ge=15, le=600)
    level: str | None = Field(default=None, max_length=60)
    reminder_enabled: bool | None = None
    reminder_offset_min: int | None = Field(default=None, ge=0, le=2880)
    venue: Literal["park", "avaks"] | None = None


class TrainingBatchIn(BaseModel):
    period_start: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    period_end: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    weekdays: list[int] = Field(min_length=1, max_length=7)
    time: str = Field(pattern=r"^\d{2}:\d{2}$")
    training_type: str = Field(default="Тренировка", min_length=1, max_length=100)
    capacity: int = Field(default=4, ge=1, le=100)
    duration_min: int = Field(default=DEFAULT_TRAINING_DURATION_MINUTES, ge=15, le=600)
    level: str = Field(default="", max_length=60)
    reminder_enabled: bool = True
    reminder_offset_min: int = Field(default=DEFAULT_REMINDER_OFFSET_MINUTES, ge=0, le=2880)


class ReminderIn(BaseModel):
    enabled: bool
    offset_min: int = Field(default=DEFAULT_REMINDER_OFFSET_MINUTES, ge=0, le=2880)


class NotesIn(BaseModel):
    notes: str = Field(default="", max_length=4000)


class NotificationsIn(BaseModel):
    enabled: bool | None = None
    notify_matches: bool | None = None
    notify_trainings: bool | None = None
    notify_messages: bool | None = None
    notify_day_before: bool | None = None


class FeedbackIn(BaseModel):
    kind: Literal["bug", "idea"]
    text: str = Field(max_length=1500)
    page: str = Field(default="", max_length=40)


class TrainerProfileIn(BaseModel):
    bio: str = Field(default="", max_length=450)


class PlayerProfileIn(BaseModel):
    skill_level: str | None = None
    show_level: bool | None = None
    about: str = Field(default="", max_length=450)
    display_mode: Literal["name", "animal"] = "name"
    show_username: bool = False
    phone: str | None = Field(default=None, max_length=32)
    notifications_enabled: bool | None = None
    notify_matches: bool | None = None
    notify_trainings: bool | None = None
    notify_messages: bool | None = None
    notify_day_before: bool | None = None
    district: str | None = None
    show_traffic: bool | None = None


class CancelIn(BaseModel):
    reason: str = Field(default="", max_length=300)


class ExtraRespondIn(BaseModel):
    response: Literal["ready", "declined", "decline", "pending"]


class ExtraConfirmIn(BaseModel):
    court_number: int
    court_booked: bool = False
    park_rental_id: str | None = Field(default=None, max_length=120)


class CoachIn(BaseModel):
    telegram_id: int | None = None
    username: str | None = Field(default=None, max_length=64)


class CoauthorIn(BaseModel):
    telegram_id: int | None = None
    username: str | None = Field(default=None, max_length=64)


class ManagerIn(BaseModel):
    enabled: bool


class ApplyIn(BaseModel):
    message: str = Field(default="", max_length=1000)


class MessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    training_id: int | None = None
    # Собеседник, если чат открыт не с основным тренером (ссылка из уведомления).
    peer_id: int | None = None
    # Клиентский ключ идемпотентности: повтор с тем же значением не дублирует сообщение.
    client_id: str = Field(default="", max_length=64)


class ParticipantIn(BaseModel):
    """Кого тренер записывает на занятие вручную."""

    user_id: int


class MatchIn(BaseModel):
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    time: str = Field(pattern=r"^\d{2}:\d{2}$")
    title: str = Field(default="Матч", min_length=1, max_length=100)
    description: str = Field(default="", max_length=450)
    location: str = Field(default="", max_length=120)
    duration_min: int = Field(default=60, ge=15, le=600)
    max_players: int = Field(default=4, ge=2, le=2147483647)
    level: str = Field(default="", max_length=60)
    inline_direct: bool = False
    inline_draft: bool = False
    notify_all: bool = False


async def _notifications_allowed(telegram_id: int, category: str) -> bool:
    """Учитывает общий тумблер и категорию уведомлений."""
    return await db.notification_enabled(telegram_id, category)


async def _can_manage_training(training: aiosqlite.Row, user_id: int) -> bool:
    return training["created_by"] == user_id or await db.is_event_coauthor(
        "training", training["id"], user_id
    )


async def _can_manage_match(match: aiosqlite.Row, user_id: int) -> bool:
    return match["created_by"] == user_id or await db.is_event_coauthor(
        "match", match["id"], user_id
    )


async def _log_moderation(
    training_id: int,
    actor_id: int,
    action: str,
    *,
    reason: str = "",
    before: Any = None,
    after: Any = None,
) -> None:
    """Пишет действие тренера; актор всегда берётся из сессии."""
    await db.log_training_moderation(
        training_id, actor_id, action, reason=reason, before=before, after=after
    )


def _training_brief_state(training: Any) -> dict[str, Any]:
    keys = (
        "title", "training_type", "start_at", "duration_min", "capacity",
        "level", "reminder_enabled", "reminder_offset_min", "deleted_at",
        "deleted_by", "cancel_reason", "venue", "court_number",
    )
    state: dict[str, Any] = {}
    for key in keys:
        state[key] = _row_value(training, key, None)
    return state


async def _resolve_user_id(payload: CoachIn | CoauthorIn) -> int | None:
    if payload.telegram_id is not None:
        return payload.telegram_id
    if payload.username:
        found = await db.find_user_by_username(payload.username)
        return int(found["telegram_id"]) if found is not None else None
    return None


_ROOM_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # без похожих 0/O и 1/I


def _new_room_code() -> str:
    """Код комнаты турнира: 8 знаков, около 40 бит энтропии."""
    return "SQ-" + "".join(secrets.choice(_ROOM_CODE_ALPHABET) for _ in range(8))


_TRAINING_BATCH_MAX_DAYS = 92
_TRAINING_BATCH_MAX_COUNT = 100


def _parse_local_epoch(date_str: str, time_str: str) -> int:
    """Локальные дата+время (в часовом поясе тренера) -> Unix UTC."""
    try:
        local = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Некорректные дата/время.") from exc
    return int(local.replace(tzinfo=settings.timezone).timestamp())


async def _extra_expiry_loop(interval_seconds: int = 60) -> None:
    """Истекает просроченные предложения дополнительной тренировки."""
    while True:
        try:
            await extra_offers.expire_offers(int(time.time()))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка в планировщике доп. тренировок")
        await asyncio.sleep(interval_seconds)


# --------------------------------------------------------------------------- #
# Жизненный цикл приложения
# --------------------------------------------------------------------------- #

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 1. Готовим директорию данных.
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)

    # 2. Инициализируем БД.
    await db.connect(str(settings.db_path))

    # 3. Гарантируем владельца в реестре тренеров и его карточку в CRM.
    await db.ensure_coach(settings.coach_telegram_id)
    # Не перезаписываем имя владельца при каждом рестарте: его карточка
    # обновляется из Telegram, когда он открывает приложение.
    await db.ensure_coach_user(settings.coach_telegram_id)

    # 4. Поднимаем бота.
    tg_bot = bot_module.create_bot()
    dp = bot_module.create_dispatcher()
    app.state.bot = tg_bot
    app.state.dp = dp
    app.state.avatar_cache = AvatarCache(settings.avatar_cache_dir)
    await app.state.avatar_cache.load_disk_usage()

    # Постоянная кнопка меню должна вести на текущую версию URL, иначе после
    # деплоя Telegram Web может открыть старый закэшированный iframe.
    _spawn(bot_module.apply_menu_button(tg_bot))

    tasks: list[asyncio.Task] = []
    polling_ctx = None

    if settings.bot_mode == "webhook":
        url = f"{settings.webhook_base_url.rstrip('/')}/telegram/webhook"
        await tg_bot.set_webhook(
            url, secret_token=settings.webhook_secret or None, drop_pending_updates=False,
            allowed_updates=dp.resolve_used_update_types()
        )
        logger.info("Webhook установлен: %s", url)
    else:
        polling_ctx = bot_module.polling_context(tg_bot, dp)
        await polling_ctx.__aenter__()
        logger.info("Запущен long-polling.")

    # 5. Закреплённые правила для существующих пользователей.
    _spawn(bot_module.ensure_rules_for_all(tg_bot))

    # 6. Фоновые планировщики напоминаний и уведомлений.
    tasks.append(asyncio.create_task(bot_module.reminder_loop(tg_bot)))
    tasks.append(asyncio.create_task(_training_notifications_loop()))
    tasks.append(asyncio.create_task(_extra_expiry_loop()))
    if settings.yandex_maps_api_key:
        tasks.append(asyncio.create_task(traffic.traffic_loop()))

    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        background = list(_background_tasks)
        for task in background:
            task.cancel()
        if background:
            await asyncio.gather(*background, return_exceptions=True)
        _background_tasks.clear()
        if polling_ctx is not None:
            await polling_ctx.__aexit__(None, None, None)
        await tg_bot.session.close()
        await db.close()


app = FastAPI(
    title="Squash Training Web App",
    lifespan=lifespan,
    docs_url="/docs" if settings.enable_api_docs else None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.enable_api_docs else None,
)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

# Сборка squashtabs лежит в app/static/squashtabs и отдаётся с нашего origin:
# турнир открывается внутри приложения, без перехода на сторонний сайт.
TABS_HTML = BASE_DIR / "static" / "squashtabs" / "index.html"

# Своя CSP: странице нужен ntfy.sh для синхронизации, а встраивать её
# разрешено только нам (frame-ancestors 'self'), не Telegram-доменам.
_TABS_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "media-src 'self' data: blob:; "
    "connect-src 'self' https://ntfy.sh; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    # Встраивать может наш origin, а также Telegram Web: мини-приложение
    # открывается в iframe, и браузер проверяет все предки цепочки. Wildcard
    # не включает корневой домен, поэтому указываем его явно.
    "frame-ancestors 'self' https://telegram.org https://*.telegram.org "
    "https://t.me https://*.t.me"
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """Базовые security-заголовки; CSP разрешает только Telegram и свой origin."""
    try:
        response = await call_next(request)
    except Exception:
        # Ошибка в обработчике не должна отдавать ответ без security-заголовков.
        logger.exception("Необработанная ошибка запроса %s", request.url.path)
        response = JSONResponse(
            {"ok": False, "error": "Внутренняя ошибка сервера"}, status_code=500
        )
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "geolocation=(), microphone=(), camera=()"
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        # Mini App может открываться в iframe из разных Telegram Web-клиентов:
        # web.telegram.org (основной), webk.telegram.org/weba.telegram.org (альт.).
        # Wildcard не совпадает с корневым доменом, поэтому он указан отдельно.
        "frame-ancestors 'self' https://telegram.org https://*.telegram.org "
        "https://t.me https://*.t.me",
    )
    path = request.url.path
    if path.startswith("/api/"):
        # Персональные данные не должны попадать в дисковый кэш WebView.
        response.headers.setdefault("Cache-Control", "no-store")
    elif path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "public, max-age=604800")
    elif path in {"/", "/coach", "/match", "/match/create"}:
        response.headers["Cache-Control"] = "no-cache"
    elif path == "/tabs":
        # Турнирная сборка — тоже HTML; не даём WebView закэшировать старую
        # версию после деплоя. ETag у FileResponse уже есть свой.
        response.headers["Cache-Control"] = "no-cache"
    return response


# --------------------------------------------------------------------------- #
# HTML-страницы
# --------------------------------------------------------------------------- #

@app.get("/", response_class=HTMLResponse)
async def page_player(request: Request):
    return _html_page_response(request, "index.html")


@app.get("/coach")
async def page_coach(request: Request):
    """Бывшая отдельная тренерская страница: теперь всё в «Расписании»."""
    return RedirectResponse(url="/", status_code=302)


@app.get("/tabs")
async def page_tabs():
    """Турнир: статическая сборка squashtabs с нашего origin, для iframe."""
    return FileResponse(
        TABS_HTML,
        media_type="text/html",
        headers={"Content-Security-Policy": _TABS_CSP},
    )


@app.get("/match", response_class=HTMLResponse)
async def page_match(request: Request):
    return _html_page_response(request, "match.html")


@app.get("/match/create", response_class=HTMLResponse)
async def page_match_create(request: Request):
    return _html_page_response(request, "match_inline_create.html")


@app.get("/healthz")
async def healthz():
    """Liveness: процесс жив и отвечает на HTTP."""
    return {"ok": True}


@app.get("/readyz")
async def readyz():
    """Readiness: живы БД и Telegram Bot API (валидный BOT_TOKEN)."""
    if not await db.ping():
        raise HTTPException(status_code=503, detail="База данных недоступна.")
    if not await _bot_is_ready():
        raise HTTPException(status_code=503, detail="Telegram Bot API недоступен.")
    return {"ok": True}


# Тело отчёта о скорости маленькое: всё, что больше, — не наш клиент.
CLIENT_TIMING_MAX_BYTES = 4096


@app.post("/api/client-timing")
async def api_client_timing(request: Request):
    """
    Обезличенные тайминги Mini App.

    Серверные логи знают только время обработки запроса. Клиент присылает,
    сколько ждал WebView: появление initData, первый экран, длительности API.
    Это позволяет отличать медленный сервер от медленного устройства/сети,
    не добавляя в логи идентификаторы пользователя.
    """
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > CLIENT_TIMING_MAX_BYTES:
        return {"ok": False}
    raw = await request.body()
    if len(raw) > CLIENT_TIMING_MAX_BYTES:
        return {"ok": False}
    try:
        payload = json.loads(raw or b"{}")
    except (ValueError, UnicodeDecodeError):
        return {"ok": False}
    if not isinstance(payload, dict):
        return {"ok": False}

    # Пропускаем только короткие скаляры: endpoint не должен превращаться
    # в канал произвольных данных в логах.
    safe: dict[str, Any] = {}
    for key, value in payload.items():
        if key == "api":
            continue
        if not isinstance(key, str) or not key or len(key) > 40:
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            safe[key] = round(float(value), 1)
        elif isinstance(value, str):
            safe[key] = value[:60]
    # Карта «endpoint → количество и максимум, мс» — единственный вложенный
    # объект, который нам действительно нужен.
    api_stats = payload.get("api")
    if isinstance(api_stats, dict):
        api_safe: dict[str, dict[str, float]] = {}
        for path, stat in list(api_stats.items())[:30]:
            if not isinstance(path, str) or not path:
                continue
            if not isinstance(stat, dict):
                continue
            count = stat.get("n")
            worst = stat.get("max")
            if (
                isinstance(count, (int, float))
                and not isinstance(count, bool)
                and isinstance(worst, (int, float))
                and not isinstance(worst, bool)
            ):
                api_safe[path[:40]] = {
                    "n": int(count),
                    "max": round(float(worst), 1),
                }
        if api_safe:
            safe["api"] = api_safe
    client = request.client.host if request.client else "-"
    logger.info(
        "client-timing %s %s", client, json.dumps(safe, ensure_ascii=False, sort_keys=True)
    )
    return {"ok": True}


# --------------------------------------------------------------------------- #
# API: профиль и настройки
# --------------------------------------------------------------------------- #

@app.get("/api/me")
async def api_me(user: Annotated[dict, Depends(current_user)]):
    return {
        "ok": True,
        "user": {
            "telegram_id": user["telegram_id"],
            "first_name": user["first_name"],
            "is_coach": bool(user["is_coach"]),
            "is_owner": bool(user.get("is_owner")),
            "is_manager": bool(user.get("is_manager")),
            "notifications_enabled": bool(user["notifications_enabled"]),
            "phone": user["phone"] or "",
            "notify_matches": bool(user["notify_matches"]),
            "notify_trainings": bool(user["notify_trainings"]),
            "notify_messages": bool(user["notify_messages"]),
            "notify_day_before": bool(user.get("notify_day_before", 1)),
            "district": user.get("district") or "",
            "show_traffic": bool(user.get("show_traffic", 1)),
            # В обычном режиме используем тот же публичный токен, что и в
            # карточках: браузер не скачивает свою аватарку дважды. В режиме
            # «животное» публичная ссылка скрыта, поэтому нужен real-токен.
            "avatar_url": _avatar_url(
                user["telegram_id"],
                real=(user["display_mode"] or "name") == "animal",
                file_id=_row_file_id(user),
            ),
            "about": user["about"] or "",
            "display_mode": user["display_mode"] or "name",
            "show_username": bool(user["show_username"]),
            "onboarding_seen": bool(user["onboarding_seen"]),
            "skill_level": user["skill_level"] or "",
            "show_level": bool(user["show_level"]),
            "animal": animal_identity(user["telegram_id"]),
        },
    }


@app.get("/api/traffic")
async def api_traffic(user: Annotated[dict, Depends(current_user)]):
    """Текущая сводка пробок из кэша; без свежих данных — available=false."""
    payload = await traffic.get_traffic_payload()
    district = str(user.get("district") or "")
    return {
        "ok": True,
        "available": bool(payload),
        "show_traffic": bool(user.get("show_traffic", 1)),
        "district": district,
        "district_title": next(
            (d["title"] for d in TRAFFIC_DISTRICTS if d["id"] == district), ""
        ),
        "traffic": payload,
    }


@app.get("/api/players/{token}")
async def api_player_profile(
    token: str, user: Annotated[dict, Depends(current_user)]
):
    """Публичный профиль игрока по узкому токену (без Telegram ID)."""
    target_id = verify_scoped_token(settings.bot_token, token, "profile", 0)
    if target_id is None:
        raise HTTPException(status_code=401, detail="Ссылка на профиль недействительна.")
    row = await db.get_user(target_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Профиль не найден.")
    identity = participant_identity(row)
    return {
        "ok": True,
        "profile": {
            **identity,
            "about": row["about"] or "",
            "username": username_for_viewer(row, coach_view=bool(user["is_coach"])),
            "username_visible": bool(row["show_username"]),
            "skill_level": row["skill_level"] if row["show_level"] or user["is_coach"] or user["telegram_id"] == target_id else "",
        },
    }


@app.post("/api/me/onboarding")
async def api_onboarding_seen(user: Annotated[dict, Depends(current_user)]):
    """Отмечает памятку первого запуска как просмотренную."""
    await db.set_onboarding_seen(user["telegram_id"])
    return {"ok": True}


@app.put("/api/me/profile")
async def api_set_player_profile(
    payload: PlayerProfileIn,
    user: Annotated[dict, Depends(current_user)],
):
    """Сохраняет «о себе» и настройки показа в списке участников."""
    try:
        if payload.skill_level is not None and payload.skill_level not in ("", *TRAINING_LEVELS):
            return error_json("Выберите допустимый уровень", 422)
        phone = None
        if payload.phone is not None:
            phone = normalize_phone(payload.phone) if payload.phone.strip() else ""
        district = None
        if payload.district is not None:
            district = payload.district.strip()
            allowed_districts = {""} | {str(d["id"]) for d in TRAFFIC_DISTRICTS}
            if district not in allowed_districts:
                return error_json("Выберите район из списка", 422)
        await db.set_player_profile(
            user["telegram_id"],
            about=sanitize_bio(payload.about),
            display_mode=payload.display_mode,
            show_username=payload.show_username,
            phone=phone,
            skill_level=payload.skill_level,
            show_level=payload.show_level,
            notifications_enabled=payload.notifications_enabled,
            notify_matches=payload.notify_matches,
            notify_trainings=payload.notify_trainings,
            notify_messages=payload.notify_messages,
            notify_day_before=payload.notify_day_before,
            district=district,
            show_traffic=payload.show_traffic,
        )
        updated = await db.get_user(user["telegram_id"])
        if updated is None:
            raise HTTPException(status_code=500, detail="Профиль не найден.")
        return {
            "ok": True,
            "profile": {
                "about": updated["about"] or "",
                "display_mode": updated["display_mode"] or "name",
                "show_username": bool(updated["show_username"]),
                "skill_level": updated["skill_level"] or "",
                "show_level": bool(updated["show_level"]),
                "phone": updated["phone"] or "",
                "notifications_enabled": bool(updated["notifications_enabled"]),
                "notify_matches": bool(updated["notify_matches"]),
                "notify_trainings": bool(updated["notify_trainings"]),
                "notify_messages": bool(updated["notify_messages"]),
                "notify_day_before": bool(updated["notify_day_before"]),
                "district": updated["district"] or "",
                "show_traffic": bool(updated["show_traffic"]),
                "animal": animal_identity(user["telegram_id"]),
            },
        }
    except ValueError as exc:
        return error_json(str(exc), 422)
    except HTTPException:
        raise
    except Exception:
        logger.exception("Ошибка сохранения профиля игрока")
        return error_json("Внутренняя ошибка сервера", 500)


@app.put("/api/me/notifications")
async def api_set_notifications(
    payload: NotificationsIn,
    user: Annotated[dict, Depends(current_user)],
):
    await db.set_notification_settings(
        user["telegram_id"],
        enabled=payload.enabled,
        matches=payload.notify_matches,
        trainings=payload.notify_trainings,
        messages=payload.notify_messages,
        day_before=payload.notify_day_before,
    )
    updated = await db.get_user(user["telegram_id"])
    if updated is None:
        raise HTTPException(status_code=500, detail="Профиль не найден.")
    return {
        "ok": True,
        "notifications_enabled": bool(updated["notifications_enabled"]),
        "notify_matches": bool(updated["notify_matches"]),
        "notify_trainings": bool(updated["notify_trainings"]),
        "notify_messages": bool(updated["notify_messages"]),
        "notify_day_before": bool(updated["notify_day_before"]),
    }


@app.post("/api/feedback")
async def api_feedback(
    payload: FeedbackIn,
    user: Annotated[dict, Depends(current_user)],
):
    """Принимает сообщение о проблеме или предложение и уведомляет тренера."""
    _feedback_limiter.check(str(user["telegram_id"]))
    text = payload.text.strip()
    if len(text) < 3:
        return error_json("Опишите проблему или предложение чуть подробнее.", 422)
    page = payload.page if payload.page in {"Расписание", "Тренировки", "Матч", "Профиль"} else "Приложение"
    try:
        await db.add_feedback(user["telegram_id"], payload.kind, text, page)
        _spawn(_notify_feedback(user, payload.kind, text, page))
        return {"ok": True, "message": "Спасибо! Сообщение отправлено."}
    except Exception:
        logger.exception("Ошибка сохранения обратной связи")
        return error_json("Не удалось отправить сообщение", 500)


@app.get("/api/me/export")
async def api_export_me(user: Annotated[dict, Depends(current_user)]):
    """Экспорт собственных данных пользователя (profile/bookings/messages)."""
    application = await db.get_application(user["telegram_id"])
    return {
        "ok": True,
        "user": {
            "telegram_id": user["telegram_id"],
            "username": user["username"],
            "first_name": user["first_name"],
            "phone": user["phone"] or "",
            "notifications_enabled": bool(user["notifications_enabled"]),
            "notify_matches": bool(user["notify_matches"]),
            "notify_trainings": bool(user["notify_trainings"]),
            "notify_messages": bool(user["notify_messages"]),
            "notify_day_before": bool(user.get("notify_day_before", 1)),
            "district": user.get("district") or "",
            "show_traffic": bool(user.get("show_traffic", 1)),
            "notes": user["notes"],
            "about": user["about"] or "",
            "display_mode": user["display_mode"] or "name",
            "show_username": bool(user["show_username"]),
            "skill_level": user["skill_level"] or "",
            "show_level": bool(user["show_level"]),
            "onboarding_seen": bool(user["onboarding_seen"]),
        },
        "bookings": [dict(row) for row in await db.list_user_bookings(user["telegram_id"])],
        "messages": [dict(row) for row in await db.list_user_messages(user["telegram_id"])],
        "feedback": [dict(row) for row in await db.list_user_feedback(user["telegram_id"])],
        "application": dict(application) if application is not None else None,
    }


@app.delete("/api/me")
async def api_delete_me(
    user: Annotated[dict, Depends(current_user)],
    confirm: bool = False,
):
    """
    Удаляет профиль игрока и его персональные данные.

    Требует `?confirm=true`. Тренер/владелец должен сначала снять роль:
    иначе удаление сломает владение занятиями.
    """
    if user.get("is_coach") or user.get("is_owner"):
        return error_json(
            "Сначала снимите роль тренера (занятия нужно передать другому).", 403
        )
    if not confirm:
        return error_json("Подтвердите удаление: ?confirm=true", 400)

    if await db.has_upcoming_owned_match(user["telegram_id"], int(time.time())):
        return error_json("Сначала отмените созданные вами предстоящие матчи.", 409)

    for entry in await db.user_matches(user["telegram_id"]):
        match = await db.get_match(entry["match_id"])
        _, promoted = await db.leave_match(entry["match_id"], user["telegram_id"])
        if match is not None and not match["deleted_at"] and promoted:
            _spawn(_notify_match_event(match, promoted, "promoted"))

    # Сначала отменяем активные записи, чтобы освободить места и продвинуть очередь.
    for booking in await db.list_user_bookings(user["telegram_id"]):
        if booking["status"] not in {"booked", "waitlist", "pending"}:
            continue
        if booking["deleted_at"]:
            continue
        training = await db.get_training(booking["training_id"])
        moved: list[int] = []
        promoted_training = await db.cancel_booking(
            booking["training_id"], user["telegram_id"], moved_to_waitlist=moved
        )
        if training is not None:
            for moved_user in moved:
                _spawn(_notify_training_event(training, moved_user, "waitlist"))
        if training is not None and promoted_training:
            _spawn(_notify_promoted(int(promoted_training), training))
        elif training is not None and (booking["status"] == "booked" or (booking["status"] == "pending" and booking["position"] > 0)):
            _spawn(_notify_training_vacancy(training, user["telegram_id"]))

    await db.delete_user_data(user["telegram_id"])
    await _avatar_store().delete_user(user["telegram_id"])
    return {"ok": True, "deleted": True}


# --------------------------------------------------------------------------- #
# API: тренировки (игрок)
# --------------------------------------------------------------------------- #

@app.get("/api/trainings")
async def api_trainings(
    user: Annotated[dict, Depends(current_user)],
    days: int | None = Query(default=None, ge=0, le=3650),
):
    """
    Расписание игрока: все будущие тренировки.

    Параметр ``days`` оставлен для совместимости и ручных проверок: если он
    задан и больше нуля, возвращается окно в N дней. По умолчанию границы
    нет — клуб видит всё расписание, а не только ближайшую неделю.
    """
    now = int(time.time())
    until = (
        int((datetime.now(tz=settings.timezone) + timedelta(days=days)).timestamp())
        if days
        else None
    )
    viewer_id = int(user["telegram_id"])
    if user.get("is_coach"):
        rows = await db.list_active_trainings(now, viewer_id)
        if until is not None:
            rows = [r for r in rows if int(r["start_at"]) <= until]
        training_ids = [row["id"] for row in rows]
        participants_by_training = await db.get_participants_full_for_trainings(
            training_ids
        )
        coauthor_ids = await db.list_coauthor_event_ids(
            "training", viewer_id, training_ids
        )
        result = []
        for row in rows:
            participants = participants_by_training.get(row["id"], [])
            item = _coach_training_item(
                row, viewer_id, participants, coauthor_ids
            )
            extra = await build_extra_view(
                row, participants, now, viewer_id=viewer_id, coach_view=True
            )
            if extra:
                item["extra"] = extra
            result.append(item)
        return {"ok": True, "trainings": result, "mode": "coach"}

    rows = await db.list_upcoming_trainings(now, until)
    training_ids = [row["id"] for row in rows]
    participants_by_training = await db.get_participants_full_for_trainings(
        training_ids
    )
    my_bookings = await db.get_bookings_for_user(viewer_id, training_ids)

    creator_ids = sorted(
        {int(row["created_by"]) for row in rows if row["created_by"] is not None}
    )
    coach_rows = await db.get_users_by_ids(creator_ids)
    result = []
    for row in rows:
        participants = participants_by_training.get(row["id"], [])
        card = _training_card(
            row,
            participants,
            my_bookings.get(row["id"]),
            viewer_id,
            coach_rows.get(row["created_by"]),
            user,
        )
        extra = await build_extra_view(
            row, participants, now, viewer_id=viewer_id, coach_view=False
        )
        if extra:
            card["extra"] = extra
        result.append(card)
    return {"ok": True, "trainings": result, "mode": "player"}


@app.get("/api/me/tournaments")
async def api_my_tournaments(user: Annotated[dict, Depends(current_user)]):
    rows = await db.list_user_tournaments(user["telegram_id"], int(time.time()))
    return {"ok": True, "tournaments": [serialize_training(row, viewer_id=user["telegram_id"]) for row in rows]}


@app.get("/api/trainings/{training_id}/tournament")
async def api_get_training_tournament(
    training_id: int, user: Annotated[dict, Depends(current_user)]
):
    training = await db.get_training(training_id)
    if training is None or training["deleted_at"]:
        return error_json("Тренировка не найдена", 404)
    can_manage = bool(user.get("is_coach")) and await _can_manage_training(training, user["telegram_id"])
    if not can_manage:
        booking = await db.get_booking(training_id, user["telegram_id"])
        if booking is None or booking["status"] != "booked":
            return error_json("Турнир доступен записанным участникам", 403)
    row = await db.get_training_tournament(training_id)
    if not can_manage and (row is None or not row["started"]):
        return error_json("Турнир пока не создан", 404)
    return {
        "ok": True, "can_manage": can_manage,
        "state": json.loads(row["state_json"]) if row else None,
        "revision": int(row["revision"]) if row else 0,
        "started": bool(row["started"]) if row else False,
    }


@app.put("/api/trainings/{training_id}/tournament")
async def api_save_training_tournament(
    training_id: int, payload: TournamentStateIn,
    user: Annotated[dict, Depends(current_user)],
):
    training = await db.get_training(training_id)
    if training is None or training["deleted_at"]:
        return error_json("Тренировка не найдена", 404)
    if not user.get("is_coach") or not await _can_manage_training(training, user["telegram_id"]):
        return error_json("Изменять турнир может только тренер занятия", 403)
    state = payload.state
    if not isinstance(state.get("players"), list) or not isinstance(state.get("schedule"), list) or not isinstance(state.get("scores"), dict):
        return error_json("Некорректные данные турнира", 422)
    try:
        raw = json.dumps(state, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return error_json("Некорректные данные турнира", 422)
    if len(raw.encode("utf-8")) > 512_000:
        return error_json("Данные турнира слишком велики", 413)
    previous = await db.get_training_tournament(training_id)
    was_started = bool(previous and previous["started"])
    if previous and json.loads(previous["state_json"]).get("finished"):
        return error_json("Турнир завершён; результаты больше нельзя изменять.", 423)
    # Завершение доступно только через отдельное подтверждённое действие.
    state.pop("finished", None)
    raw = json.dumps(state, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    started = bool(state["schedule"])
    if not await db.save_training_tournament(training_id, raw, payload.revision, started):
        return error_json("Турнир уже изменён в другом окне. Обновите данные.", 409)
    if started:
        _spawn(_drain_tournament_notification_jobs())
    elif was_started and not started:
        await db.expire_event_notifications("training_tournament", training_id)
    return {"ok": True, "revision": payload.revision + 1}


@app.post("/api/trainings/{training_id}/tournament/finish")
async def api_finish_training_tournament(
    training_id: int, payload: TournamentFinishIn,
    user: Annotated[dict, Depends(current_user)],
):
    training = await db.get_training(training_id)
    if training is None or training["deleted_at"]:
        return error_json("Тренировка не найдена", 404)
    if not user.get("is_coach") or not await _can_manage_training(training, user["telegram_id"]):
        return error_json("Завершить турнир может только тренер занятия", 403)
    row = await db.get_training_tournament(training_id)
    if row is None or not row["started"]:
        return error_json("Сначала создайте сетку", 400)
    state = json.loads(row["state_json"])
    if row["revision"] != payload.revision:
        return error_json("Турнир изменён в другом окне. Обновите данные.", 409)
    if state.get("finished"):
        return {"ok": True, "revision": row["revision"]}
    if not tournament_summary.complete(state):
        return error_json("Сначала завершите все матчи, включая плей-офф.", 400)
    state["finished"] = True
    raw = json.dumps(state, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if not await db.save_training_tournament(training_id, raw, payload.revision, True):
        return error_json("Турнир изменён в другом окне. Обновите данные.", 409)
    _spawn(_drain_tournament_notification_jobs())
    return {"ok": True, "revision": payload.revision + 1}


@app.post("/api/trainings/{training_id}/room")
async def api_training_room(
    training_id: int, user: Annotated[dict, Depends(current_user)]
):
    """
    Код комнаты squashtabs для занятия.

    Турнир открывает участник записи (записан, в очереди или с заявкой) либо
    тренер занятия. Код случайный и хранится на сервере: ntfy не авторизует
    топики, поэтому выводить его из адреса приложения нельзя — кто знает код,
    тот читает состав и может подменить счёт.
    """
    try:
        training = await db.get_training(training_id)
        if training is None or training["deleted_at"]:
            return error_json("Тренировка не найдена", 404)
        booking = await db.get_booking(training_id, user["telegram_id"])
        is_participant = (
            booking is not None
            and booking["status"] in {"booked", "waitlist", "pending"}
        )
        if not is_participant and not await _can_manage_training(
            training, user["telegram_id"]
        ):
            return error_json("Турнир доступен участникам занятия", 403)
        code = training["room_code"]
        if not code:
            await db.set_training_room(training_id, _new_room_code())
            # Перечитываем: параллельный тап мог записать свой код первым.
            code = await db.get_training_room(training_id)
        return {"ok": True, "code": code}
    except Exception:
        logger.exception("Ошибка кода комнаты турнира")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/trainings/{training_id}/book")
async def api_book(training_id: int, user: Annotated[dict, Depends(current_user)]):
    _booking_limiter.check(str(user["telegram_id"]))
    try:
        training = await db.get_training(training_id)
        if training is None or training["deleted_at"]:
            return error_json("Тренировка не найдена", 404)
        if training["start_at"] <= int(time.time()):
            return error_json("Тренировка уже началась", 400)
        if _phone_required_for_new_events() and not user["phone"]:
            return error_json("Укажите телефон в настройках профиля, чтобы записаться.", 403)

        moved: list[int] = []
        status = await db.book_training(
            training_id,
            user["telegram_id"],
            training["capacity"],
            requires_approval=settings.require_event_approval,
            moved_to_waitlist=moved,
        )
        for moved_user in moved:
            _spawn(_notify_training_event(training, moved_user, "waitlist"))
        _spawn(
            _notify_training_event(
                training,
                user["telegram_id"],
                status,
                actor_id=user["telegram_id"],
            )
        )
        if status == "pending":
            msg = "Заявка отправлена тренеру."
        elif status == "booked":
            msg = "Вы записаны!"
        else:
            msg = "Мест нет — вы в листе ожидания."
        return {
            "ok": True,
            "status": status,
            "message": msg,
            "training": await _single_training_card(training_id, user["telegram_id"]),
        }
    except Exception:
        logger.exception("Ошибка записи на тренировку")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/trainings/{training_id}/cancel")
async def api_cancel(training_id: int, user: Annotated[dict, Depends(current_user)]):
    _booking_limiter.check(str(user["telegram_id"]))
    try:
        training = await db.get_training(training_id)
        if training is None or training["deleted_at"]:
            return error_json("Тренировка не найдена", 404)

        booking = await db.get_booking(training_id, user["telegram_id"])
        if booking is None or booking["status"] not in {
            "pending", "booked", "waitlist"
        }:
            return error_json("Вы не записаны на эту тренировку", 400)

        seconds_left = training["start_at"] - int(time.time())
        # Правило: игрок не может выйти из тренировки, если до старта меньше 4.5 ч.
        if seconds_left <= 0:
            return error_json("Тренировка уже началась — отмена недоступна.", 403)
        if seconds_left < BOOKING_CANCEL_LOCK_MINUTES * 60:
            return error_json(
                "Отмена недоступна: до старта меньше 4.5 часов. Свяжитесь с тренером.", 403
            )

        moved: list[int] = []
        promoted = await db.cancel_booking(training_id, user["telegram_id"], moved_to_waitlist=moved)
        for moved_user in moved:
            _spawn(_notify_training_event(training, moved_user, "waitlist"))
        _spawn(
            _notify_training_event(
                training,
                user["telegram_id"],
                "cancelled",
                actor_id=user["telegram_id"],
            )
        )
        if promoted:
            _spawn(_notify_promoted(int(promoted), training))
        elif booking["status"] == "booked" or (booking["status"] == "pending" and booking["position"] > 0):
            _spawn(_notify_training_vacancy(training, user["telegram_id"]))
        return {
            "ok": True,
            "promoted": promoted or None,
            "training": await _single_training_card(training_id, user["telegram_id"]),
        }
    except Exception:
        logger.exception("Ошибка отмены записи")
        return error_json("Внутренняя ошибка сервера", 500)


@app.get("/calendar/{training_id}.ics")
async def api_calendar(
    training_id: int,
    token: str = "",
    x_init_data: Annotated[str, Header(alias="X-Init-Data")] = "",
    init_data: Annotated[str, Query(alias="initData")] = "",
):
    """
    Отдаёт .ics для добавления тренировки в календарь смартфона.

    Авторизация — узким токеном из поля ``ics_token`` (выдаётся API вместе с
    занятием). Для совместимости принимается и обычный заголовок X-Init-Data.
    Полный initData в query принимается только в dev-режиме
    (``ALLOW_DEV_INIT_DATA=true``), чтобы не светить bearer-токен в логах.
    """
    allowed = False
    if token:
        allowed = (
            verify_scoped_token(settings.bot_token, token, "ics", training_id)
            is not None
        )
    elif x_init_data:
        try:
            await _authenticate(x_init_data)
            allowed = True
        except HTTPException:
            allowed = False
    elif settings.allow_dev_init_data and init_data:
        try:
            await _authenticate(init_data)
            allowed = True
        except HTTPException:
            allowed = False

    if not allowed:
        raise HTTPException(status_code=401, detail="Требуется авторизация.")

    training = await db.get_training_with_count(training_id)
    if training is None or training["deleted_at"]:
        raise HTTPException(status_code=404, detail="Тренировка не найдена.")
    ics = build_ics(training)
    return Response(
        content=ics,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="squash-{training_id}.ics"'},
    )


# --------------------------------------------------------------------------- #
# API: матчи игроков
# --------------------------------------------------------------------------- #

@app.get("/api/matches")
async def api_matches(user: Annotated[dict, Depends(current_user)], days: int = 30):
    days = max(1, min(days, 90))
    now = int(time.time())
    until = int((datetime.now(tz=settings.timezone) + timedelta(days=days)).timestamp())
    rows = await db.list_upcoming_matches(now, until)
    match_ids = [r["id"] for r in rows]
    participants = await db.get_match_players_for_matches(match_ids)
    creator_ids = sorted(
        {int(r["created_by"]) for r in rows if r["created_by"] is not None}
    )
    creators = await db.get_users_by_ids(creator_ids)
    coauthor_ids = await db.list_coauthor_event_ids(
        "match", user["telegram_id"], match_ids
    )
    result = [
        serialize_match(
            row,
            participants.get(row["id"], []),
            creators.get(row["created_by"]),
            user["telegram_id"],
            row["id"] in coauthor_ids,
        )
        for row in rows
    ]
    return {"ok": True, "matches": result}


@app.post("/api/matches")
async def api_create_match(
    payload: MatchIn, user: Annotated[dict, Depends(current_user)]
):
    _match_create_limiter.check(str(user["telegram_id"]))
    try:
        if _phone_required_for_new_events() and not user["phone"]:
            return error_json("Укажите телефон в настройках профиля, чтобы создать матч.", 403)
        start_at = _parse_local_epoch(payload.date, payload.time)
        if start_at <= int(time.time()):
            return error_json("Нельзя создать матч в прошлом", 400)
        level = (payload.level or "").strip()
        if level and level not in TRAINING_LEVELS:
            return error_json("Неизвестный уровень игры", 422)
        match_id = await db.create_match(
            title=payload.title.strip(),
            description=sanitize_bio(payload.description),
            location=(payload.location or "").strip(),
            start_at=start_at,
            duration_min=payload.duration_min,
            max_players=payload.max_players,
            level=level,
            created_by=user["telegram_id"],
            inline_direct=payload.inline_direct,
            inline_draft=payload.inline_draft,
            notify_all=payload.notify_all,
        )
        await db.join_match(
            match_id, user["telegram_id"], payload.max_players, approved=True
        )
        created_match = await db.get_match(match_id)
        if created_match is not None and not payload.inline_draft:
            _spawn(_notify_match_event(created_match, user["telegram_id"], "joined"))
            _spawn(_refresh_existing_match_feeds(int(time.time())))
            if payload.notify_all:
                _spawn(_notify_new_match(created_match))
        return {
            "ok": True,
            "id": match_id,
            "match": await _match_snapshot(match_id, user["telegram_id"]),
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Ошибка создания матча")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/matches/{match_id}/room")
async def api_match_room(
    match_id: int, user: Annotated[dict, Depends(current_user)]
):
    """Код комнаты squashtabs для матча: участникам и организаторам."""
    try:
        match = await db.get_match(match_id)
        if match is None or match["deleted_at"]:
            return error_json("Матч не найден", 404)
        players = await db.get_match_players(match_id)
        is_participant = any(
            p["telegram_id"] == user["telegram_id"] and p["status"] == "booked"
            for p in players
        )
        if not is_participant and not await _can_manage_match(
            match, user["telegram_id"]
        ):
            return error_json("Турнир доступен участникам матча", 403)
        code = match["room_code"]
        if not code:
            await db.set_match_room(match_id, _new_room_code())
            code = await db.get_match_room(match_id)
        return {"ok": True, "code": code}
    except Exception:
        logger.exception("Ошибка кода комнаты матча")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/matches/{match_id}/join")
async def api_join_match(
    match_id: int, user: Annotated[dict, Depends(current_user)]
):
    _match_join_limiter.check(str(user["telegram_id"]))
    try:
        match = await db.get_match(match_id)
        if match is None or match["deleted_at"] or not _row_value(match, "published", 1):
            return error_json("Матч не найден", 404)
        if match["start_at"] <= int(time.time()):
            return error_json("Матч уже начался", 400)
        if _phone_required_for_new_events() and not user["phone"]:
            return error_json("Укажите телефон в настройках профиля, чтобы присоединиться.", 403)
        status = await db.join_match(
            match_id,
            user["telegram_id"],
            match["max_players"],
            requires_approval=settings.require_event_approval and not _row_value(match, "inline_direct", 0),
            distinguish_existing=True,
        )
        if status.startswith("existing:"):
            return {
                "ok": True,
                "status": status.removeprefix("existing:"),
                "already_joined": True,
                "match": await _match_snapshot(match_id, user["telegram_id"]),
            }
        if status == "unavailable":
            return error_json("Матч не найден", 404)
        if status == "started":
            return error_json("Матч уже начался", 400)
        if status == "full":
            return error_json("Мест нет", 409)
        if status == "pending":
            _spawn(_notify_match_request(match, user["telegram_id"]))
        else:
            _spawn(_notify_match_event(match, user["telegram_id"], "joined"))
        return {
            "ok": True,
            "status": status,
            "match": await _match_snapshot(match_id, user["telegram_id"]),
        }
    except Exception:
        logger.exception("Ошибка входа в матч")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/matches/{match_id}/requests/{user_id}/approve")
async def api_approve_match_request(
    match_id: int, user_id: int, user: Annotated[dict, Depends(current_user)]
):
    try:
        match = await db.get_match(match_id)
        if (
            match is None
            or match["deleted_at"]
            or not await _can_manage_match(match, user["telegram_id"])
        ):
            return error_json("Матч не найден", 404)
        status = await db.approve_match_player(match_id, user_id, user["telegram_id"])
        if not status:
            return error_json("Заявка не найдена", 404)
        _spawn(_notify_match_event(match, user_id, status))
        return {
            "ok": True,
            "status": status,
            "match": await _match_snapshot(match_id, user["telegram_id"]),
        }
    except Exception:
        logger.exception("Ошибка подтверждения заявки на матч")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/matches/{match_id}/requests/{user_id}/reject")
async def api_reject_match_request(
    match_id: int, user_id: int, user: Annotated[dict, Depends(current_user)]
):
    try:
        match = await db.get_match(match_id)
        if (
            match is None
            or match["deleted_at"]
            or not await _can_manage_match(match, user["telegram_id"])
        ):
            return error_json("Матч не найден", 404)
        if not await db.reject_match_player(
            match_id, user_id, user["telegram_id"]
        ):
            return error_json("Заявка не найдена", 404)
        _spawn(_notify_match_event(match, user_id, "rejected"))
        return {
            "ok": True,
            "match": await _match_snapshot(match_id, user["telegram_id"]),
        }
    except Exception:
        logger.exception("Ошибка отклонения заявки на матч")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/matches/{match_id}/leave")
async def api_leave_match(
    match_id: int, user: Annotated[dict, Depends(current_user)]
):
    _match_join_limiter.check(str(user["telegram_id"]))
    try:
        match = await db.get_match(match_id)
        if match is None or match["deleted_at"]:
            return error_json("Матч не найден", 404)
        if match["start_at"] <= int(time.time()):
            return error_json("Матч уже начался", 400)
        removed, promoted = await db.leave_match(match_id, user["telegram_id"])
        if not removed:
            return error_json("Вы не участвуете в этом матче", 400)
        _spawn(_notify_match_event(match, user["telegram_id"], "left"))
        if promoted is not None:
            _spawn(_notify_match_event(match, promoted, "promoted"))
        return {
            "ok": True,
            "match": await _match_snapshot(match_id, user["telegram_id"]),
        }
    except Exception:
        logger.exception("Ошибка выхода из матча")
        return error_json("Внутренняя ошибка сервера", 500)


@app.delete("/api/matches/{match_id}")
async def api_delete_match(
    match_id: int, user: Annotated[dict, Depends(current_user)]
):
    try:
        match = await db.get_match(match_id)
        if (
            match is None
            or match["deleted_at"]
            or match["created_by"] != user["telegram_id"]
        ):
            return error_json("Матч не найден", 404)
        await db.delete_match(match_id)
        deleted_match = await db.get_match(match_id)
        if deleted_match is not None:
            _spawn(_notify_match_deleted(deleted_match))
        _spawn(_refresh_existing_match_feeds(int(time.time())))
        return {"ok": True}
    except Exception:
        logger.exception("Ошибка удаления матча")
        return error_json("Внутренняя ошибка сервера", 500)


# --------------------------------------------------------------------------- #
# API: тренер
# --------------------------------------------------------------------------- #

@app.get("/api/coach/trainings")
async def api_coach_trainings(coach: Annotated[dict, Depends(require_coach)]):
    """Предстоящие тренировки ТЕКУЩЕГО тренера (только свои)."""
    rows = await db.list_active_trainings(int(time.time()), coach["telegram_id"])
    training_ids = [r["id"] for r in rows]
    participants_by_training = await db.get_participants_full_for_trainings(training_ids)
    coauthor_ids = await db.list_coauthor_event_ids(
        "training", coach["telegram_id"], training_ids
    )
    now = int(time.time())
    trainings = []
    for r in rows:
        participants = participants_by_training.get(r["id"], [])
        item = _coach_training_item(
            r, coach["telegram_id"], participants, coauthor_ids
        )
        extra = await build_extra_view(
            r, participants, now,
            viewer_id=coach["telegram_id"], coach_view=True,
        )
        if extra:
            item["extra"] = extra
        trainings.append(item)
    return {"ok": True, "trainings": trainings}


@app.get("/api/coach/trainings/{training_id}")
async def api_coach_training(
    training_id: int, coach: Annotated[dict, Depends(require_coach)]
):
    """Одно своё занятие; чужое не раскрываем (404)."""
    training = await db.get_training(training_id)
    if (
        training is None
        or training["deleted_at"]
        or not await _can_manage_training(training, coach["telegram_id"])
    ):
        return error_json("Тренировка не найдена", 404)
    return {
        "ok": True,
        "training": await _coach_training_snapshot(
            training_id, coach["telegram_id"]
        ),
    }


@app.get("/api/coach/pending")
async def api_coach_pending(coach: Annotated[dict, Depends(require_coach)]):
    """Счётчик заявок на занятия — для точки на панели тренера."""
    pending = await db.count_pending_for_coach(coach["telegram_id"], int(time.time()))
    return {"ok": True, "pending_count": pending}


@app.get("/api/coach/history")
async def api_coach_history(
    coach: Annotated[dict, Depends(require_coach)], limit: int = 100
):
    """История: прошедшие занятия текущего тренера."""
    limit = max(1, min(limit, 500))
    rows = await db.list_history_trainings(
        int(time.time()), coach["telegram_id"], limit
    )
    return {
        "ok": True,
        "trainings": [
            serialize_training(r, viewer_id=coach["telegram_id"]) for r in rows
        ],
    }


@app.get("/api/coach/deleted")
async def api_coach_deleted(
    coach: Annotated[dict, Depends(require_coach)], limit: int = 100
):
    """Корзина текущего тренера."""
    limit = max(1, min(limit, 500))
    rows = await db.list_deleted_trainings(coach["telegram_id"], limit)
    return {
        "ok": True,
        "trainings": [
            serialize_training(r, viewer_id=coach["telegram_id"]) for r in rows
        ],
    }


@app.post("/api/coach/trainings")
async def api_create_training(payload: TrainingIn, coach: Annotated[dict, Depends(require_coach)]):
    try:
        start_at = _parse_local_epoch(payload.date, payload.time)
        if start_at <= int(time.time()):
            return error_json("Нельзя создать тренировку в прошлом", 400)

        level = (payload.level or "").strip()
        if level and level not in TRAINING_LEVELS:
            return error_json("Неизвестный уровень игры", 422)

        # Человеческий фактор №1: защита от двойного тапа / повторной отправки.
        # При совпадении времени и типа возвращаем 409, а не создаём дубль.
        if not payload.force:
            duplicate = await db.find_duplicate_training(
                start_at, payload.training_type, coach["telegram_id"]
            )
            if duplicate is not None:
                return JSONResponse(
                    status_code=409,
                    content={
                        "ok": False,
                        "error": "Такая тренировка уже есть в расписании.",
                        "duplicate_id": duplicate["id"],
                    },
                )

        training_id = await db.create_training(
            title=payload.training_type,
            training_type=payload.training_type,
            start_at=start_at,
            capacity=payload.capacity,
            duration_min=payload.duration_min,
            reminder_offset_min=payload.reminder_offset_min,
            reminder_enabled=payload.reminder_enabled,
            created_by=coach["telegram_id"],
            level=level,
            venue=payload.venue,
        )
        return {"ok": True, "id": training_id}
    except HTTPException:
        # Ошибки валидации даты/времени должны оставаться 422, а не 500.
        raise
    except Exception:
        logger.exception("Ошибка создания тренировки")
        return error_json("Внутренняя ошибка сервера", 500)


@app.patch("/api/coach/trainings/{training_id}")
async def api_edit_training(
    training_id: int, payload: TrainingEditIn, coach: Annotated[dict, Depends(require_coach)]
):
    training = await db.get_training(training_id)
    if training is None or training["deleted_at"] or not await _can_manage_training(training, coach["telegram_id"]):
        return error_json("Тренировка не найдена", 404)
    now = int(time.time())
    if training["start_at"] <= now:
        return error_json("Начавшуюся тренировку изменить нельзя", 400)
    training_type = payload.training_type.strip()
    if not training_type:
        return error_json("Укажите название тренировки", 422)
    level = payload.level.strip() if payload.level is not None else None
    if level and level not in TRAINING_LEVELS:
        return error_json("Неизвестный уровень игры", 422)
    if payload.capacity is not None:
        booked = await db.count_booked(training_id)
        if payload.capacity < booked:
            return error_json(
                f"Лимит мест не может быть меньше числа записанных ({booked})", 422
            )
    start_at = _parse_local_epoch(payload.date, payload.time)
    if start_at <= now:
        return error_json("Нельзя перенести тренировку в прошлое", 400)
    duplicate = await db.find_duplicate_training(start_at, training_type, training["created_by"])
    if duplicate is not None and duplicate["id"] != training_id:
        return error_json("Такая тренировка уже есть в расписании.", 409)

    changed_time = int(training["start_at"]) != start_at
    changed_type = training_type != training["training_type"]
    changed_capacity = (
        payload.capacity is not None
        and int(payload.capacity) != int(training["capacity"])
    )
    changed_duration = (
        payload.duration_min is not None
        and int(payload.duration_min) != int(training["duration_min"])
    )
    changed_level = level is not None and level != (training["level"] or "")
    changed_venue = (
        payload.venue is not None
        and payload.venue != (_row_value(training, "venue", "park") or "park")
    )
    changed_reminder = (
        payload.reminder_enabled is not None
        and bool(payload.reminder_enabled) != bool(training["reminder_enabled"])
    ) or (
        payload.reminder_offset_min is not None
        and int(payload.reminder_offset_min) != int(training["reminder_offset_min"])
    )
    if not (
        changed_time or changed_type or changed_capacity
        or changed_duration or changed_level or changed_venue or changed_reminder
    ):
        return {"ok": True}

    if not await db.update_training_details(
        training_id,
        training_type,
        start_at,
        capacity=payload.capacity,
        duration_min=payload.duration_min,
        level=level,
        venue=payload.venue,
        reminder_enabled=payload.reminder_enabled,
        reminder_offset_min=payload.reminder_offset_min,
    ):
        return error_json("Тренировка не найдена", 404)
    updated = await db.get_training(training_id)
    if updated is not None:
        await db.cancel_active_extra_offers(training_id, "source_changed")
        await _log_moderation(
            training_id,
            coach["telegram_id"],
            "edit",
            before=_training_brief_state(training),
            after=_training_brief_state(updated),
        )
        # Длительность тоже меняет «когда» в уведомлениях и статусных карточках.
        _spawn(_notify_training_changed(updated, changed_time or changed_duration))
        if (
            changed_capacity
            and payload.capacity is not None
            and payload.capacity > int(training["capacity"])
        ):
            # Новые места сразу достаются очереди, а не ждут отмены записи.
            for user_id in await db.fill_training_waitlist(training_id):
                _spawn(_notify_promoted(user_id, updated))
    return {"ok": True}


async def _notify_training_changed(training: aiosqlite.Row, changed_time: bool) -> None:
    """Обновляет уведомления и сообщает участникам об изменении занятия."""
    if changed_time:
        await _delete_training_status_messages(training["id"])
    participants = await db.get_participants(training["id"])
    await _notify_training_event(training)
    for player in participants:
        user_id = int(player["telegram_id"])
        status = str(player["status"])
        if status not in {"booked", "waitlist", "pending"}:
            continue
        await _notify_training_event(training, user_id, status, actor_id=user_id)
        if await _notifications_allowed(user_id, "trainings"):
            await _send_user_message(user_id, "Изменена тренировка.\n\n🏸 " + _training_brief(training))


@app.post("/api/coach/trainings/batch")
async def api_create_training_batch(
    payload: TrainingBatchIn, coach: Annotated[dict, Depends(require_coach)]
):
    """Создаёт занятия по выбранным дням недели в заданном периоде."""
    try:
        try:
            start_day = datetime.strptime(payload.period_start, "%Y-%m-%d").date()
            end_day = datetime.strptime(payload.period_end, "%Y-%m-%d").date()
            start_time = datetime.strptime(payload.time, "%H:%M").time()
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail="Некорректная дата или время."
            ) from exc

        if end_day < start_day:
            return error_json("Дата окончания раньше начала", 422)
        if (end_day - start_day).days > _TRAINING_BATCH_MAX_DAYS:
            return error_json("Период слишком длинный: максимум 92 дня", 422)

        weekdays = sorted(set(payload.weekdays))
        if not weekdays or any(day < 0 or day > 6 for day in weekdays):
            return error_json("Некорректные дни недели", 422)

        level = (payload.level or "").strip()
        if level and level not in TRAINING_LEVELS:
            return error_json("Неизвестный уровень игры", 422)

        dates = []
        cursor = start_day
        while cursor <= end_day:
            if cursor.weekday() in weekdays:
                dates.append(cursor)
            cursor += timedelta(days=1)
        if not dates:
            return error_json("В выбранном периоде нет таких дней недели", 422)
        if len(dates) > _TRAINING_BATCH_MAX_COUNT:
            return error_json("Слишком много тренировок: максимум 100", 422)

        created: list[int] = []
        skipped: list[dict[str, str]] = []
        now = int(time.time())
        for day in dates:
            start_at = int(
                datetime.combine(day, start_time)
                .replace(tzinfo=settings.timezone)
                .timestamp()
            )
            date_str = day.isoformat()
            if start_at <= now:
                skipped.append({"date": date_str, "reason": "past"})
                continue
            duplicate = await db.find_duplicate_training(
                start_at, payload.training_type, coach["telegram_id"]
            )
            if duplicate is not None:
                skipped.append({"date": date_str, "reason": "duplicate"})
                continue
            training_id = await db.create_training(
                title=payload.training_type,
                training_type=payload.training_type,
                start_at=start_at,
                capacity=payload.capacity,
                duration_min=payload.duration_min,
                reminder_offset_min=payload.reminder_offset_min,
                reminder_enabled=payload.reminder_enabled,
                created_by=coach["telegram_id"],
                level=level,
            )
            created.append(training_id)

        return {
            "ok": True,
            "created": created,
            "created_count": len(created),
            "skipped": skipped,
            "skipped_count": len(skipped),
        }
    except HTTPException:
        raise
    except Exception:
        logger.exception("Ошибка массового создания тренировок")
        return error_json("Внутренняя ошибка сервера", 500)


async def _cancel_training_impl(
    training_id: int, coach: dict[str, Any], reason: str = ""
) -> JSONResponse | dict[str, Any]:
    try:
        training = await db.get_training(training_id)
        if (
            training is None
            or training["deleted_at"]
            or not await _can_manage_training(training, coach["telegram_id"])
        ):
            return error_json("Тренировка не найдена", 404)
        await db.soft_delete_training(
            training_id, coach["telegram_id"], (reason or "").strip()[:300]
        )
        await db.cancel_active_extra_offers(training_id, "source_changed")
        updated = await db.get_training(training_id)
        await _log_moderation(
            training_id,
            coach["telegram_id"],
            "cancel",
            reason=(reason or "").strip()[:300],
            before=_training_brief_state(training),
            after=_training_brief_state(updated) if updated is not None else {},
        )
        _spawn(_notify_training_deleted(training))
        return {"ok": True, "restorable": True}
    except Exception:
        logger.exception("Ошибка удаления тренировки")
        return error_json("Внутренняя ошибка сервера", 500)


@app.delete("/api/coach/trainings/{training_id}")
async def api_delete_training(training_id: int, coach: Annotated[dict, Depends(require_coach)]):
    """Мягкое удаление (совместимость со старыми клиентами)."""
    return await _cancel_training_impl(training_id, coach)


@app.post("/api/coach/trainings/{training_id}/cancel")
async def api_cancel_training(
    training_id: int,
    coach: Annotated[dict, Depends(require_coach)],
    payload: CancelIn | None = None,
):
    """Мягко отменить занятие; причина необязательна и пишется в журнал."""
    reason = payload.reason if payload is not None else ""
    return await _cancel_training_impl(training_id, coach, reason)


@app.post("/api/coach/trainings/{training_id}/restore")
async def api_restore_training(training_id: int, coach: Annotated[dict, Depends(require_coach)]):
    """Восстановление тренировки из корзины (только будущей)."""
    try:
        training = await db.get_training(training_id)
        if (
            training is None
            or not training["deleted_at"]
            or not await _can_manage_training(training, coach["telegram_id"])
        ):
            return error_json("Тренировка не найдена в корзине", 404)
        if int(training["start_at"]) <= int(time.time()):
            return error_json("Нельзя восстановить прошедшую тренировку", 400)
        duplicate = await db.find_duplicate_training(
            int(training["start_at"]), training["training_type"], training["created_by"]
        )
        if duplicate is not None and int(duplicate["id"]) != int(training_id):
            return error_json("Такая тренировка уже есть в расписании.", 409)
        await db.restore_training(training_id)
        updated = await db.get_training(training_id)
        await _log_moderation(
            training_id,
            coach["telegram_id"],
            "restore",
            before=_training_brief_state(training),
            after=_training_brief_state(updated) if updated is not None else {},
        )
        _spawn(_notify_training_restored(training))
        return {"ok": True}
    except Exception:
        logger.exception("Ошибка восстановления тренировки")
        return error_json("Внутренняя ошибка сервера", 500)


@app.delete("/api/coach/trainings/{training_id}/purge")
async def api_purge_training(training_id: int, coach: Annotated[dict, Depends(require_coach)]):
    """Безвозвратное удаление — только автор или владелец, только из корзины."""
    try:
        training = await db.get_training(training_id)
        if (
            training is None
            or not training["deleted_at"]
            or (
                training["created_by"] != coach["telegram_id"]
                and not coach.get("is_owner")
            )
        ):
            return error_json("В корзине такой тренировки нет", 404)
        await _log_moderation(
            training_id,
            coach["telegram_id"],
            "purge",
            before=_training_brief_state(training),
        )
        await db.purge_training(training_id)
        return {"ok": True}
    except Exception:
        logger.exception("Ошибка очистки тренировки")
        return error_json("Внутренняя ошибка сервера", 500)


@app.get("/api/coach/trainings/{training_id}/participants")
async def api_coach_participants(training_id: int, coach: Annotated[dict, Depends(require_coach)]):
    """Участники своего занятия; чужое занятие не раскрываем (404)."""
    try:
        training = await db.get_training(training_id)
        if (
            training is None
            or training["deleted_at"]
            or not await _can_manage_training(training, coach["telegram_id"])
        ):
            return error_json("Тренировка не найдена", 404)
        rows = await db.get_participants_full(training_id)
        return {
            "ok": True,
            "participants": [_serialize_coach_participant(r) for r in rows],
        }
    except Exception:
        logger.exception("Ошибка чтения участников")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/coach/trainings/{training_id}/participants")
async def api_coach_add_participant(
    training_id: int,
    payload: ParticipantIn,
    coach: Annotated[dict, Depends(require_coach)],
):
    """
    Тренер записывает существующего игрока из базы.

    Нужно, когда игрок не может записаться сам и передаёт просьбу устно:
    карточку не создаём, берём уже существующую. Место выдаётся сразу —
    подтверждение тренера здесь и есть согласие.
    """
    try:
        training = await db.get_training(training_id)
        if (
            training is None
            or training["deleted_at"]
            or not await _can_manage_training(training, coach["telegram_id"])
        ):
            return error_json("Тренировка не найдена", 404)
        if training["start_at"] <= int(time.time()):
            return error_json("Тренировка уже началась", 400)
        if await db.get_user(payload.user_id) is None:
            return error_json("Игрок не найден", 404)

        booking = await db.get_booking(training_id, payload.user_id)
        if booking is not None and booking["status"] in {
            "pending", "booked", "waitlist"
        }:
            return {"ok": True, "status": booking["status"], "already": True}

        moved: list[int] = []
        status = await db.book_training(
            training_id,
            payload.user_id,
            training["capacity"],
            respect_waitlist=True,
            moved_to_waitlist=moved,
        )
        for moved_user in moved:
            _spawn(_notify_training_event(training, moved_user, "waitlist"))
        await db.cancel_active_extra_offers(training_id, "source_changed")
        await _log_moderation(
            training_id,
            coach["telegram_id"],
            "add",
            after={"user_id": payload.user_id, "status": status},
        )
        _spawn(
            _notify_training_event(
                training, payload.user_id, status, actor_id=coach["telegram_id"]
            )
        )
        return {
            "ok": True,
            "status": status,
            "already": False,
            "training": await _coach_training_snapshot(
                training_id, coach["telegram_id"]
            ),
        }
    except Exception:
        logger.exception("Ошибка ручной записи игрока")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/coach/trainings/{training_id}/participants/{user_id}/approve")
async def api_coach_approve_participant(
    training_id: int, user_id: int, coach: Annotated[dict, Depends(require_coach)]
):
    """Подтверждает заявку: выдаёт место или ставит в очередь."""
    try:
        training = await db.get_training(training_id)
        if (
            training is None
            or training["deleted_at"]
            or not await _can_manage_training(training, coach["telegram_id"])
        ):
            return error_json("Тренировка не найдена", 404)
        booking = await db.get_booking(training_id, user_id)
        if booking is None:
            return error_json("Заявка не найдена", 404)
        if booking["status"] != "pending":
            return error_json("Заявка уже рассмотрена", 409)
        moved: list[int] = []
        status = await db.approve_booking(training_id, user_id, moved_to_waitlist=moved)
        for moved_user in moved:
            _spawn(_notify_training_event(training, moved_user, "waitlist"))
        if not status:
            return error_json("Заявка не найдена", 404)
        await db.cancel_active_extra_offers(training_id, "source_changed")
        await _log_moderation(
            training_id,
            coach["telegram_id"],
            "approve",
            before={"user_id": user_id, "status": "pending"},
            after={"user_id": user_id, "status": status},
        )
        _spawn(
            _notify_training_event(
                training,
                user_id,
                status,
                actor_id=coach["telegram_id"],
            )
        )
        return {
            "ok": True,
            "status": status,
            "training": await _coach_training_snapshot(
                training_id, coach["telegram_id"]
            ),
        }
    except Exception:
        logger.exception("Ошибка подтверждения заявки")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/coach/trainings/{training_id}/participants/{user_id}/reject")
async def api_coach_reject_participant(
    training_id: int, user_id: int, coach: Annotated[dict, Depends(require_coach)]
):
    """Отклоняет заявку на тренировку."""
    try:
        training = await db.get_training(training_id)
        if (
            training is None
            or training["deleted_at"]
            or not await _can_manage_training(training, coach["telegram_id"])
        ):
            return error_json("Тренировка не найдена", 404)
        booking = await db.get_booking(training_id, user_id)
        if booking is None:
            return error_json("Заявка не найдена", 404)
        if booking["status"] != "pending":
            return error_json("Заявка уже рассмотрена", 409)
        advanced: list[int] = []
        if not await db.reject_booking(training_id, user_id, advanced=advanced):
            return error_json("Заявка не найдена", 404)
        await db.cancel_active_extra_offers(training_id, "source_changed")
        await _log_moderation(
            training_id,
            coach["telegram_id"],
            "reject",
            before={"user_id": user_id, "status": "pending"},
            after={"user_id": user_id, "status": "rejected"},
        )
        _spawn(
            _notify_training_event(
                training,
                user_id,
                "rejected",
                actor_id=coach["telegram_id"],
            )
        )
        for next_user in advanced:
            _spawn(_notify_promoted(next_user, training))
        if not advanced and booking is not None and booking["position"] > 0:
            _spawn(_notify_training_vacancy(training, user_id))
        return {
            "ok": True,
            "training": await _coach_training_snapshot(
                training_id, coach["telegram_id"]
            ),
        }
    except Exception:
        logger.exception("Ошибка отклонения заявки")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/coach/trainings/{training_id}/participants/{user_id}/cancel")
async def api_coach_cancel_participant(
    training_id: int, user_id: int, coach: Annotated[dict, Depends(require_coach)]
):
    """Человеческий фактор №3: тренер убирает игрока (с возможностью вернуть)."""
    try:
        training = await db.get_training(training_id)
        if (
            training is None
            or training["deleted_at"]
            or not await _can_manage_training(training, coach["telegram_id"])
        ):
            return error_json("Тренировка не найдена", 404)
        booking = await db.get_booking(training_id, user_id)
        if booking is None or booking["status"] not in {"booked", "waitlist"}:
            return error_json("Записи не существует", 404)
        moved: list[int] = []
        promoted = await db.cancel_booking(training_id, user_id, moved_to_waitlist=moved)
        await db.cancel_active_extra_offers(training_id, "source_changed")
        await _log_moderation(
            training_id,
            coach["telegram_id"],
            "remove",
            before={"user_id": user_id, "status": booking["status"]},
            after={"user_id": user_id, "status": "cancelled", "promoted": promoted or None},
        )
        for moved_user in moved:
            _spawn(_notify_training_event(training, moved_user, "waitlist"))
        _spawn(
            _notify_participant_removed(
                user_id, training, actor_id=coach["telegram_id"]
            )
        )
        if promoted:
            _spawn(_notify_promoted(int(promoted), training))
        elif booking["status"] == "booked":
            _spawn(_notify_training_vacancy(training, user_id))
        return {
            "ok": True,
            "promoted": promoted or None,
            "training": await _coach_training_snapshot(
                training_id, coach["telegram_id"]
            ),
        }
    except Exception:
        logger.exception("Ошибка снятия игрока")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/coach/trainings/{training_id}/participants/{user_id}/restore")
async def api_coach_restore_participant(
    training_id: int, user_id: int, coach: Annotated[dict, Depends(require_coach)]
):
    """Возврат случайно снятого игрока (в место или в очередь по FIFO)."""
    try:
        training = await db.get_training(training_id)
        if (
            training is None
            or training["deleted_at"]
            or not await _can_manage_training(training, coach["telegram_id"])
        ):
            return error_json("Тренировка не найдена", 404)
        if await db.get_user(user_id) is None:
            return error_json("Игрок не найден", 404)
        booking = await db.get_booking(training_id, user_id)
        if booking is None or booking["status"] != "cancelled":
            return error_json("Можно вернуть только снятого игрока", 400)
        moved: list[int] = []
        status = await db.restore_booking(training_id, user_id, training["capacity"], moved_to_waitlist=moved)
        await db.cancel_active_extra_offers(training_id, "source_changed")
        await _log_moderation(
            training_id,
            coach["telegram_id"],
            "restore_participant",
            before={"user_id": user_id, "status": "cancelled"},
            after={"user_id": user_id, "status": status},
        )
        for moved_user in moved:
            _spawn(_notify_training_event(training, moved_user, "waitlist"))
        _spawn(
            _notify_participant_restored(
                user_id, training, status, actor_id=coach["telegram_id"]
            )
        )
        return {
            "ok": True,
            "status": status,
            "training": await _coach_training_snapshot(
                training_id, coach["telegram_id"]
            ),
        }
    except Exception:
        logger.exception("Ошибка возврата игрока")
        return error_json("Внутренняя ошибка сервера", 500)


@app.patch("/api/coach/trainings/{training_id}/reminder")
async def api_update_reminder(
    training_id: int,
    payload: ReminderIn,
    coach: Annotated[dict, Depends(require_coach)],
):
    try:
        training = await db.get_training(training_id)
        if (
            training is None
            or training["deleted_at"]
            or not await _can_manage_training(training, coach["telegram_id"])
        ):
            return error_json("Тренировка не найдена", 404)
        await db.update_reminder_settings(
            training_id, enabled=payload.enabled, offset_min=payload.offset_min
        )
        await _log_moderation(
            training_id,
            coach["telegram_id"],
            "reminder",
            before={
                "enabled": bool(training["reminder_enabled"]),
                "offset_min": int(training["reminder_offset_min"]),
            },
            after={
                "enabled": bool(payload.enabled),
                "offset_min": int(payload.offset_min),
            },
        )
        return {"ok": True}
    except Exception:
        logger.exception("Ошибка обновления напоминания")
        return error_json("Внутренняя ошибка сервера", 500)


@app.get("/api/coach/players")
async def api_players(
    coach: Annotated[dict, Depends(require_coach)],
    q: Annotated[str | None, Query(max_length=100)] = None,
):
    query = (q or "").strip()
    rows = await db.list_players(query or None)
    total = len(rows) if not query else await db.count_players()
    return {
        "ok": True,
        "players": [
            {
                **participant_identity(r),
                "telegram_id": r["telegram_id"],
                "username": username_for_viewer(r, coach_view=True),
                "username_visible": bool(r["show_username"]),
                "phone": r["phone"] or "",
                "about": r["about"] or "",
                "display_mode": r["display_mode"] or "name",
                "notes": r["notes"],
                "notifications_enabled": bool(r["notifications_enabled"]),
            }
            for r in rows
        ],
        "total": total,
        "matched": len(rows),
        "query": query,
    }


@app.get("/api/coach/players/count")
async def api_players_count(coach: Annotated[dict, Depends(require_coach)]):
    """Лёгкий счётчик для свёрнутого списка: без карточек и аватарок."""
    return {"ok": True, "total": await db.count_players()}


@app.put("/api/coach/players/{telegram_id}/notes")
async def api_set_notes(
    telegram_id: int,
    payload: NotesIn,
    coach: Annotated[dict, Depends(require_coach)],
):
    try:
        if await db.get_user(telegram_id) is None:
            return error_json("Игрок не найден", 404)
        await db.set_user_notes(telegram_id, payload.notes)
        return {"ok": True}
    except Exception:
        logger.exception("Ошибка сохранения заметок")
        return error_json("Внутренняя ошибка сервера", 500)


# --------------------------------------------------------------------------- #
# API: уровни и публичный профиль тренера
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# API: дополнительная тренировка из очереди
# --------------------------------------------------------------------------- #

async def _extra_view_for(
    training_id: int, viewer_id: int, *, coach_view: bool = False
) -> dict[str, Any] | None:
    training = await db.get_training(training_id)
    if training is None or training["deleted_at"]:
        return None
    participants = await db.get_participants_full(training_id)
    return await build_extra_view(
        training,
        participants,
        int(time.time()),
        viewer_id=viewer_id,
        coach_view=coach_view,
    )


async def _notify_extra_invites(offer_id: int, text: str) -> None:
    """Личное уведомление приглашённых игроков (best effort)."""
    try:
        offer = await db.get_extra_offer(offer_id)
        if offer is None:
            return
        invites = await db.list_extra_invites(offer_id)
        for invite in invites:
            if invite["dismissed_at"]:
                continue
            await _send_user_message(int(invite["user_id"]), text)
    except Exception:
        logger.info("Не удалось уведомить приглашённых доп. тренировки", exc_info=True)


def _extra_offer_text(offer: aiosqlite.Row, *, title: str = "") -> str:
    start = _local_time(int(offer["candidate_start_at"]))
    direction = "на час позже" if offer["direction"] == "later" else "на час раньше"
    name = html.escape(title or "Дополнительная тренировка")
    return (
        f"🏸 <b>{name}</b>\n"
        f"Свободный слот {direction}: {start.strftime('%d.%m.%Y в %H:%M')}.\n"
        "Откройте расписание и ответьте: «Я готов прийти» или «Не смогу»."
    )


@app.post("/api/coach/trainings/{training_id}/extra/offer")
async def api_coach_extra_offer(
    training_id: int, coach: Annotated[dict, Depends(require_coach)]
):
    """Тренер предлагает игрокам из очереди дополнительный час."""
    training = await db.get_training(training_id)
    if (
        training is None
        or training["deleted_at"]
        or not await _can_manage_training(training, coach["telegram_id"])
    ):
        return error_json("Тренировка не найдена", 404)
    offer_id, status, candidate = await extra_offers.create_offer(
        training_id, coach["telegram_id"], int(time.time())
    )
    if offer_id is None:
        messages = {
            "not_eligible": "Условия для дополнительной тренировки не выполнены",
            "no_slot": "Свободного часа или корта нет",
            "active_exists": "Предложение уже отправлено",
            "not_found": "Тренировка не найдена",
        }
        return error_json(messages.get(status, "Не удалось создать предложение"), 409)
    if status == "created":
        offer = await db.get_extra_offer(offer_id)
        if offer is not None:
            _spawn(
                _notify_extra_invites(
                    offer_id, _extra_offer_text(offer, title=training["training_type"] or training["title"])
                )
            )
        await _log_moderation(
            training_id,
            coach["telegram_id"],
            "extra_offer",
            after={"offer_id": offer_id, "candidate": candidate},
        )
    return {
        "ok": True,
        "status": status,
        "offer_id": offer_id,
        "extra": await _extra_view_for(
            training_id, coach["telegram_id"], coach_view=True
        ),
    }


@app.get("/api/trainings/{training_id}/extra")
async def api_training_extra(
    training_id: int, user: Annotated[dict, Depends(current_user)]
):
    training = await db.get_training(training_id)
    if training is None or training["deleted_at"]:
        return error_json("Тренировка не найдена", 404)
    is_coach = bool(user.get("is_coach")) and await _can_manage_training(
        training, user["telegram_id"]
    )
    if user.get("is_coach") and not is_coach:
        return error_json("Тренировка не найдена", 404)
    return {
        "ok": True,
        "extra": await _extra_view_for(
            training_id, int(user["telegram_id"]), coach_view=is_coach
        ),
    }


async def _respond_to_extra(
    offer_id: int, user_id: int, response: str
) -> JSONResponse | dict[str, Any]:
    now = int(time.time())
    ok, status, fallback_id = await extra_offers.respond_to_offer(
        offer_id, user_id, response, now
    )
    if not ok:
        return error_json(
            {
                "not_invited": "Вы не приглашены в это предложение",
                "expired": "Время ответа истекло",
                "closed": "Предложение уже закрыто",
                "not_found": "Предложение не найдено",
                "bad_response": "Некорректный ответ",
            }.get(status, "Не удалось сохранить ответ"),
            409 if status in {"expired", "closed"} else 403,
        )
    offer = await db.get_extra_offer(offer_id)
    if offer is not None and status in {"pending_coach", "declined_by_player", "cancelled_slot_taken"}:
        if status == "pending_coach":
            await _send_user_message(
                int(offer["coach_id"]),
                "✅ Оба игрока готовы прийти на дополнительную тренировку. "
                "Забронируйте корт в Park Krasnodar и подтвердите создание.",
            )
        elif status == "cancelled_slot_taken":
            await _send_user_message(
                int(offer["coach_id"]),
                "⚠️ Корт на выбранный час уже заняли — ищем запасной слот.",
            )
    view = None
    if offer is not None:
        view = await _extra_view_for(
            int(offer["source_training_id"]), user_id, coach_view=False
        )
    return {
        "ok": True,
        "status": status,
        "offer_id": offer_id,
        "fallback_offer_id": fallback_id,
        "extra": view,
    }


@app.post("/api/extra/{offer_id}/respond")
async def api_extra_respond(
    offer_id: int,
    payload: ExtraRespondIn,
    user: Annotated[dict, Depends(current_user)],
):
    response = "declined" if payload.response == "decline" else payload.response
    return await _respond_to_extra(offer_id, int(user["telegram_id"]), response)


@app.post("/api/trainings/{training_id}/extra/respond")
async def api_training_extra_respond(
    training_id: int,
    payload: ExtraRespondIn,
    user: Annotated[dict, Depends(current_user)],
):
    """Ответ на карточке: при необходимости лениво создаёт предложение."""
    training = await db.get_training(training_id)
    if training is None or training["deleted_at"]:
        return error_json("Тренировка не найдена", 404)
    offer = await db.get_active_extra_offer(training_id)
    if offer is None:
        offer_id, status, _ = await extra_offers.create_offer(
            training_id, int(training["created_by"]), int(time.time())
        )
        if offer_id is None:
            message = (
                "Условия для дополнительной тренировки не выполнены"
                if status == "not_eligible"
                else "Свободного часа или корта нет"
            )
            return error_json(message, 409)
        offer = await db.get_extra_offer(offer_id)
        assert offer is not None
        _spawn(
            _notify_extra_invites(
                offer_id,
                _extra_offer_text(offer, title=training["training_type"] or training["title"]),
            )
        )
    response = "declined" if payload.response == "decline" else payload.response
    return await _respond_to_extra(int(offer["id"]), int(user["telegram_id"]), response)


@app.post("/api/extra/{offer_id}/dismiss")
async def api_extra_dismiss(
    offer_id: int, user: Annotated[dict, Depends(current_user)]
):
    ok = await db.dismiss_extra_offer(offer_id, int(user["telegram_id"]))
    if not ok:
        return error_json("Предложение не найдено", 404)
    return {"ok": True}


async def _extra_offer_for_coach(
    offer_id: int, coach: dict[str, Any]
) -> aiosqlite.Row | JSONResponse:
    offer = await db.get_extra_offer(offer_id)
    if offer is None:
        return error_json("Предложение не найдено", 404)
    training = await db.get_training(int(offer["source_training_id"]))
    if (
        training is None
        or not await _can_manage_training(training, coach["telegram_id"])
    ):
        return error_json("Предложение не найдено", 404)
    return offer


@app.post("/api/coach/extra/{offer_id}/confirm")
async def api_coach_extra_confirm(
    offer_id: int,
    payload: ExtraConfirmIn,
    coach: Annotated[dict, Depends(require_coach)],
):
    offer = await _extra_offer_for_coach(offer_id, coach)
    if isinstance(offer, JSONResponse):
        return offer
    ok, status, new_training_id = await extra_offers.confirm_offer(
        offer_id,
        coach["telegram_id"],
        court_number=payload.court_number,
        court_booked=payload.court_booked,
    )
    if not ok:
        return error_json(
            {
                "court_not_booked": "Отметьте, что корт забронирован в Park Krasnodar",
                "bad_court": "Номер корта — 1, 2 или 3",
                "closed": "Предложение уже закрыто",
                "expired": "Срок брони корта истёк",
                "source_changed": "Исходная тренировка или очередь изменились",
                "slot_taken": "Час уже занят в расписании SQASSIT",
            }.get(status, "Не удалось подтвердить предложение"),
            409,
        )
    source_training_id = int(offer["source_training_id"])
    await _log_moderation(
        source_training_id,
        coach["telegram_id"],
        "extra_confirm",
        after={
            "offer_id": offer_id,
            "training_id": new_training_id,
            "court_number": payload.court_number,
            "park_rental_id": payload.park_rental_id,
        },
    )
    training = await db.get_training(new_training_id) if new_training_id else None
    if training is not None:
        text = (
            "✅ Дополнительная тренировка создана! "
            f"{_extra_offer_text(offer, title=training['training_type'])}"
        )
        _spawn(_notify_extra_invites(offer_id, text))
        _spawn(_notify_training_changed(training, False))
    return {
        "ok": True,
        "training_id": new_training_id,
        "training": (
            await _coach_training_snapshot(new_training_id, coach["telegram_id"])
            if new_training_id
            else None
        ),
    }


@app.post("/api/coach/extra/{offer_id}/decline")
async def api_coach_extra_decline(
    offer_id: int,
    coach: Annotated[dict, Depends(require_coach)],
    payload: CancelIn | None = None,
):
    offer = await _extra_offer_for_coach(offer_id, coach)
    if isinstance(offer, JSONResponse):
        return offer
    if offer["status"] not in {"collecting", "pending_coach"}:
        return error_json("Предложение уже закрыто", 409)
    reason = (payload.reason if payload is not None else "") or "declined_by_coach"
    await db.set_extra_offer_status(offer_id, "declined_by_coach", cancel_reason=reason[:120])
    await _log_moderation(
        int(offer["source_training_id"]),
        coach["telegram_id"],
        "extra_decline",
        reason=reason[:120],
        after={"offer_id": offer_id},
    )
    return {
        "ok": True,
        "extra": await _extra_view_for(
            int(offer["source_training_id"]), coach["telegram_id"], coach_view=True
        ),
    }


@app.post("/api/coach/extra/{offer_id}/slot-taken")
async def api_coach_extra_slot_taken(
    offer_id: int, coach: Annotated[dict, Depends(require_coach)]
):
    offer = await _extra_offer_for_coach(offer_id, coach)
    if isinstance(offer, JSONResponse):
        return offer
    ok, fallback_id = await extra_offers.slot_taken_offer(offer_id, int(time.time()))
    if not ok:
        return error_json("Предложение уже закрыто", 409)
    await _log_moderation(
        int(offer["source_training_id"]),
        coach["telegram_id"],
        "extra_slot_taken",
        after={"offer_id": offer_id, "fallback_offer_id": fallback_id},
    )
    if fallback_id is not None:
        fallback = await db.get_extra_offer(fallback_id)
        source = await db.get_training(int(offer["source_training_id"]))
        if fallback is not None:
            _spawn(
                _notify_extra_invites(
                    fallback_id,
                    _extra_offer_text(
                        fallback,
                        title=(source["training_type"] or source["title"]) if source else "",
                    ),
                )
            )
    return {
        "ok": True,
        "fallback_offer_id": fallback_id,
        "extra": await _extra_view_for(
            int(offer["source_training_id"]), coach["telegram_id"], coach_view=True
        ),
    }


@app.get("/api/coach/moderation-log")
async def api_coach_moderation_log(
    coach: Annotated[dict, Depends(require_coach)],
    training_id: int | None = None,
    limit: int = Query(default=100, ge=1, le=500),
):
    rows = await db.list_moderation_log_for_coach(
        coach["telegram_id"], training_id=training_id, limit=limit
    )
    items = []
    for row in rows:
        try:
            before = json.loads(row["before_json"] or "{}")
        except (TypeError, ValueError):
            before = {}
        try:
            after = json.loads(row["after_json"] or "{}")
        except (TypeError, ValueError):
            after = {}
        items.append({
            "id": row["id"],
            "training_id": row["training_id"],
            "actor_id": row["actor_id"],
            "actor_name": row["actor_name"] or "",
            "action": row["action"],
            "reason": row["reason"] or "",
            "before": before,
            "after": after,
            "created_at": row["created_at"],
        })
    return {"ok": True, "log": items}


@app.get("/api/levels")
async def api_levels(user: Annotated[dict, Depends(current_user)]):
    """Справочник уровней игры для формы тренера."""
    return {"ok": True, "levels": list(TRAINING_LEVELS)}


@app.get("/api/coach/profile")
async def api_get_coach_profile(coach: Annotated[dict, Depends(require_coach)]):
    return {"ok": True, "profile": serialize_coach(await db.get_user(coach["telegram_id"]))}


@app.put("/api/coach/profile")
async def api_set_coach_profile(
    payload: TrainerProfileIn,
    coach: Annotated[dict, Depends(require_coach)],
):
    """Сохраняет публичный профиль тренера (кратко о себе)."""
    try:
        await db.set_trainer_profile(coach["telegram_id"], sanitize_bio(payload.bio))
        return {"ok": True, "profile": serialize_coach(await db.get_user(coach["telegram_id"]))}
    except Exception:
        logger.exception("Ошибка сохранения профиля тренера")
        return error_json("Внутренняя ошибка сервера", 500)


@app.post("/api/messages/coach")
async def api_message_coach(payload: MessageIn, user: Annotated[dict, Depends(current_user)]):
    """
    Личное сообщение тренеру. Сохраняем в БД и доставляем через бота в фоне
    (чтобы недоступность Telegram не блокировала ответ игроку).
    Тренер читает переписку в панели /coach — без показа Telegram ID игрока.
    """
    _message_limiter.check(str(user["telegram_id"]))
    text = (payload.text or "").strip()
    if not text:
        return error_json("Пустое сообщение.", 422)

    # Сообщение уходит тренеру того занятия, на карточке которого нажали «Написать».
    coach_id = settings.coach_telegram_id
    if payload.peer_id is not None and payload.training_id is None:
        if (
            payload.peer_id != settings.coach_telegram_id
            and not await db.is_coach_id(payload.peer_id)
        ):
            return error_json("Тренер не найден.", 404)
        coach_id = payload.peer_id
    if payload.training_id is not None:
        training = await db.get_training(payload.training_id)
        if training is None or training["deleted_at"]:
            return error_json("Тренировка не найдена.", 404)
        coach_id = training["created_by"] or coach_id

    try:
        message_id, created = await db.add_message_once(
            user["telegram_id"], coach_id, text, payload.client_id.strip()
        )
    except db.MessageConflict:
        return error_json(
            "Сообщение с этим ключом уже отправлено с другим текстом.", 409
        )
    if not created:
        # Повторный POST (двойной тап/ретрай): отвечаем успехом без дубля и рассылки.
        return {"ok": True, "message_id": message_id, "duplicate": True}
    sender_name = (
        animal_identity(user["telegram_id"])["name"]
        if user.get("display_mode") == "animal"
        else (user["first_name"] or "Игрок")
    )
    _spawn(_deliver_to_coach(coach_id, user["telegram_id"], sender_name, text))
    return {"ok": True, "message_id": message_id, "duplicate": False}


def _serialize_chat_message(row: aiosqlite.Row, viewer_id: int) -> dict[str, Any]:
    return {
        "id": row["id"],
        "from_me": row["from_user"] == viewer_id,
        "text": row["text"],
        "created_at": row["created_at"],
    }


@app.get("/api/messages/thread")
async def api_player_thread(
    user: Annotated[dict, Depends(current_user)],
    peer_id: Annotated[int | None, Query(ge=1)] = None,
    training_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before_id: Annotated[int | None, Query(ge=1)] = None,
    after_id: Annotated[int | None, Query(ge=1)] = None,
):
    """Переписка с тренером. Собеседник задаётся training_id или peer_id."""
    viewer_id = user["telegram_id"]
    peer = peer_id or settings.coach_telegram_id
    if peer_id is not None and training_id is None:
        if (
            peer_id != settings.coach_telegram_id
            and not await db.is_coach_id(peer_id)
        ):
            return error_json("Тренер не найден.", 404)
    elif training_id is not None:
        # Тренера занятия не отдаём клиенту как telegram_id: сервер сам
        # определяет собеседника по тренировке.
        training = await db.get_training(training_id)
        if training is None or training["deleted_at"]:
            return error_json("Тренировка не найдена.", 404)
        peer = training["created_by"] or peer
    rows, has_more = await db.list_user_thread(
        viewer_id, peer_id=peer, limit=limit, before_id=before_id, after_id=after_id
    )
    if before_id is None:
        # Открытый чат (в том числе при опросе) считается прочитанным.
        await db.mark_chat_read(viewer_id, peer)
    unread = await db.unread_by_peer(viewer_id)
    return {
        "ok": True,
        "peer_id": peer,
        "peer": await _peer_coach_info(peer),
        "has_more": has_more,
        "messages": [_serialize_chat_message(r, viewer_id) for r in rows],
        "unread": sum(unread.values()),
    }


@app.get("/api/messages/conversations")
async def api_player_conversations(user: Annotated[dict, Depends(current_user)]):
    """Диалоги игрока: с кем переписка, последнее сообщение и непрочитанные."""
    rows = await db.list_conversations(user["telegram_id"], limit=50)
    conversations = []
    for row in rows:
        peer = await _peer_coach_info(int(row["other_id"]))
        conversations.append({
            **peer,
            "last_text": row["text"],
            "last_at": row["created_at"],
            "last_from": row["from_user"],
            "unread": row["unread"],
        })
    return {"ok": True, "conversations": conversations}


@app.get("/api/messages/unread")
async def api_player_unread(user: Annotated[dict, Depends(current_user)]):
    counts = await db.unread_by_peer(user["telegram_id"])
    return {
        "ok": True,
        "count": sum(counts.values()),
        "peers": {str(peer): count for peer, count in counts.items()},
    }


@app.get("/api/coach/messages")
async def api_coach_messages(coach: Annotated[dict, Depends(require_coach)]):
    rows = await db.list_coach_conversations(coach["telegram_id"])
    return {
        "ok": True,
        "conversations": [
            {
                "telegram_id": r["other_id"],
                "first_name": animal_identity(r["other_id"])["name"]
                if r["display_mode"] == "animal"
                else (r["first_name"] or "Игрок"),
                "avatar_url": ""
                if r["display_mode"] == "animal"
                else _avatar_url(
                    r["other_id"], real=True, file_id=_row_file_id(r)
                ),
                "last_text": r["text"],
                "last_at": r["created_at"],
                "last_from": r["from_user"],
                "unread": r["unread"],
                "anonymous": r["display_mode"] == "animal",
                "avatar_emoji": animal_identity(r["other_id"])["emoji"]
                if r["display_mode"] == "animal"
                else "",
            }
            for r in rows
        ],
    }


@app.get("/api/coach/messages/{user_id}")
async def api_coach_thread(
    user_id: int,
    coach: Annotated[dict, Depends(require_coach)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before_id: Annotated[int | None, Query(ge=1)] = None,
    after_id: Annotated[int | None, Query(ge=1)] = None,
):
    peer_row = await db.get_user(user_id)
    if peer_row is None:
        return error_json("Игрок не найден.", 404)
    rows, has_more = await db.list_coach_thread(
        coach["telegram_id"], user_id, limit=limit, before_id=before_id, after_id=after_id
    )
    if before_id is None:
        await db.mark_chat_read(coach["telegram_id"], user_id)
    return {
        "ok": True,
        "peer": _peer_player_info(peer_row),
        "has_more": has_more,
        "messages": [_serialize_chat_message(r, coach["telegram_id"]) for r in rows],
    }


@app.post("/api/coach/messages/{user_id}")
async def api_coach_reply(
    user_id: int, payload: MessageIn, coach: Annotated[dict, Depends(require_coach)]
):
    _message_limiter.check(str(coach["telegram_id"]))
    text = (payload.text or "").strip()
    if not text:
        return error_json("Пустое сообщение.", 422)
    if await db.get_user(user_id) is None:
        return error_json("Игрок не найден.", 404)
    try:
        message_id, created = await db.add_message_once(
            coach["telegram_id"], user_id, text, payload.client_id.strip()
        )
    except db.MessageConflict:
        return error_json(
            "Сообщение с этим ключом уже отправлено с другим текстом.", 409
        )
    if not created:
        return {"ok": True, "message_id": message_id, "duplicate": True}
    _spawn(_notify_new_chat_message(user_id, coach["telegram_id"]))
    return {"ok": True, "message_id": message_id, "duplicate": False}



async def _send_chat_ping(
    chat_id: int, peer_id: int, text: str, *, coach: bool
) -> None:
    """
    Свежее сообщение-уведомление о новом личном сообщении.

    Старую карточку удаляем: edit_message_text не даёт push, а её запись с
    истёкшим delete_at «отравляла» бы новое уведомление. Одно живое
    уведомление на собеседника — и каждый раз с уведомлением.
    """
    record = None
    try:
        record = await db.get_event_notification("chat", peer_id, chat_id, chat_id)
    except Exception:
        logger.info("Не удалось прочитать прошлое уведомление", exc_info=True)
    if record is not None:
        message_id = int(record["message_id"] or 0)
        if message_id:
            with suppress(Exception):
                await app.state.bot.delete_message(chat_id, message_id)
        await db.delete_event_notification_by_id(record["id"])
    with suppress(Exception):
        await _send_event_notification(
            "chat", peer_id, chat_id, chat_id, text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="Открыть чат",
                    web_app=WebAppInfo(url=bot_module._chat_url(peer_id, coach=coach)),
                )
            ]]),
        )


async def _notify_new_chat_message(telegram_id: int, author_id: int) -> None:
    """Уведомление о сообщении без текста: переписка остаётся в приложении."""
    if not await _notifications_allowed(telegram_id, "messages"):
        return
    await _send_chat_ping(
        telegram_id, author_id,
        "✉️ Новое сообщение от тренера в приложении.", coach=False,
    )



async def _notify_feedback(
    user: dict[str, Any], kind: str, text: str, page: str
) -> None:
    """Отправляет обратную связь в чат тренера с кнопкой ответа."""
    label = "🐞 <b>Проблема</b>" if kind == "bug" else "💡 <b>Предложение</b>"
    name = html.escape(
        participant_identity(cast(aiosqlite.Row, user))["first_name"] or "Игрок"
    )
    lines = [label, f"👤 {name}"]
    if page:
        lines.append(f"📍 {html.escape(page)}")
    lines.extend(["", html.escape(text)])
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text="Открыть приложение",
                web_app=WebAppInfo(url=bot_module._web_app_url()),
            )
        ]]
    )
    try:
        await bot_module.send_temporary_notification(
            app.state.bot, settings.coach_telegram_id,
            "\n".join(lines),
            reply_markup=keyboard,
        )
    except Exception:
        logger.warning("Не удалось доставить обратную связь", exc_info=True)


async def _deliver_to_coach(coach_id: int, sender_id: int, sender_name: str, text: str) -> None:
    """Фоновая доставка сообщения тренеру: без текста, с переходом в чат."""
    if not await _notifications_allowed(coach_id, "messages"):
        return
    await _send_chat_ping(
        coach_id, sender_id,
        "✉️ Новое сообщение в приложении.",
        coach=True,
    )


def _training_brief(training: aiosqlite.Row) -> str:
    """Короткое описание занятия для уведомлений (HTML-экранированное)."""
    start = _local_time(training["start_at"])
    training_type = html.escape(training["training_type"] or "Тренировка")
    return f"{training_type} · {start.strftime('%d.%m.%Y в %H:%M')}"


async def _send_user_message(
    telegram_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    """Best-effort уведомление пользователя; недоступность Telegram не ломает API."""
    try:
        await bot_module.send_temporary_notification(
            app.state.bot, telegram_id, text, reply_markup=reply_markup
        )
    except Exception:
        logger.info("Не удалось отправить уведомление %s", telegram_id, exc_info=True)


async def _send_event_notification(
    kind: str,
    entity_id: int,
    chat_id: int,
    user_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> str:
    """
    Одно обновляемое сообщение на событие и чат.

    Сначала пытаемся отредактировать ранее отправленное сообщение, чтобы
    у тренера/организатора и игрока не росла лента одинаковых уведомлений.
    Возвращает способ доставки: sent | edited | same | failed — по нему
    вызывающий код решает, нужно ли отдельное всплывающее уведомление
    (Telegram не присылает push на edit_message_text).
    """
    try:
        record = await db.get_event_notification(kind, entity_id, chat_id, user_id)
        message_id = int(record["message_id"] or 0) if record is not None else 0
        if (
            message_id
            and record is not None
            and record["text"] == text
            and reply_markup is None
        ):
            return "same"
        if message_id:
            try:
                await app.state.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=reply_markup,
                )
                await db.save_event_notification(
                    kind, entity_id, chat_id, user_id, message_id, text
                )
                return "edited"
            except Exception as exc:
                if "message is not modified" in str(exc).lower():
                    await db.save_event_notification(
                        kind, entity_id, chat_id, user_id, message_id, text
                    )
                    return "same"
                logger.info("Не удалось обновить сообщение %s", chat_id, exc_info=True)
        sent = await app.state.bot.send_message(
            chat_id, text, reply_markup=reply_markup
        )
        new_id = int(getattr(sent, "message_id", 0) or 0)
        await db.save_event_notification(
            kind, entity_id, chat_id, user_id, new_id, text
        )
        return "sent"
    except Exception:
        logger.info("Не удалось отправить уведомление %s", chat_id, exc_info=True)
        return "failed"


def _training_header(training: aiosqlite.Row, coach_name: str = "") -> str:
    """Первая строка уведомления: «Тип: уровень - тренер»."""
    training_type = str(_row_value(training, "training_type") or "Тренировка")
    level = str(_row_value(training, "level") or "")
    coach = (coach_name or "").strip()
    details = " - ".join(part for part in (level, coach) if part)
    if details:
        training_type += f": {details}"
    return html.escape(training_type)


def _training_datetime(training: aiosqlite.Row) -> str:
    """Дата и время занятия в утверждённом формате: 26.10 / 19:00."""
    return _local_time(training["start_at"]).strftime("%d.%m / %H:%M")


async def _training_coach_name(training: aiosqlite.Row) -> str:
    """Имя тренера для заголовка; занятие всегда создаёт тренер."""
    creator = _row_value(training, "created_by", None)
    if not creator:
        return ""
    try:
        row = await db.get_user(int(creator))
    except Exception:
        logger.info("Не удалось прочитать тренера %s", creator, exc_info=True)
        return ""
    return str(_row_value(row, "first_name") or "") if row is not None else ""


def _append_numbered_names(
    lines: list[str], rows: list[aiosqlite.Row], limit: int = 25
) -> None:
    """Нумерованный список имён; длинные списки обрезаются многоточием."""
    for index, row in enumerate(rows[:limit], start=1):
        name = participant_identity(row)["first_name"]
        lines.append(f"{index}. {html.escape(name)}")
    if len(rows) > limit:
        lines.append("…")


def _training_participants_text(
    training: aiosqlite.Row,
    participants: list[aiosqlite.Row],
    coach_name: str = "",
) -> str:
    """Сводка занятия в утверждённом формате: уровень - тренер, дата, список."""
    booked = [p for p in participants if _row_status(p) == "booked"]
    lines = [
        _training_header(training, coach_name),
        _training_datetime(training),
        "Записаны:",
    ]
    if booked:
        _append_numbered_names(lines, booked)
    else:
        lines.append("Пока никто не записан")
    if training["deleted_at"]:
        lines.append("Тренировка отменена")
    return "\n".join(lines)


def _training_alert_text(
    training: aiosqlite.Row, coach_name: str, status: str, actor_name: str
) -> str:
    """Короткое отдельное уведомление тренеру об изменении записи."""
    actions = {
        "pending": "Новая заявка",
        "booked": "Новая запись",
        "waitlist": "В лист ожидания",
        "cancelled": "Отмена записи",
        "rejected": "Заявка отклонена",
        "promoted": "Место освободилось",
    }
    action = actions.get(status, "Изменение записи")
    return (
        f"{action}: {html.escape(actor_name)}\n"
        f"{_training_header(training, coach_name)}\n"
        f"{_training_datetime(training)}"
    )


def _training_player_alert_text(
    training: aiosqlite.Row, coach_name: str, status: str
) -> str:
    """Короткое отдельное уведомление игроку: правка сообщения не даёт push."""
    return (
        f"{_training_player_status(status)}\n"
        f"{_training_player_header(training, coach_name)}\n"
        f"{_training_datetime(training)}"
    )


async def _training_actor_name(
    actor_id: int | None, participants: list[aiosqlite.Row]
) -> str:
    """Имя того, кто изменил запись; после отмены берём профиль из БД."""
    if actor_id is None:
        return "Игрок"
    row = next(
        (p for p in participants if p["telegram_id"] == actor_id),
        None,
    )
    if row is None:
        row = await db.get_user(actor_id)
    if row is None:
        return "Игрок"
    return str(participant_identity(row)["first_name"])


def _training_player_header(training: aiosqlite.Row, coach_name: str = "") -> str:
    """Заголовок для игрока: «Тип: уровень. Тренер: имя»."""
    training_type = str(_row_value(training, "training_type") or "Тренировка")
    level = str(_row_value(training, "level") or "")
    coach = (coach_name or "").strip()
    header = training_type
    if level:
        header += f": {level}"
    if coach:
        header += f". Тренер: {coach}"
    return html.escape(header)


def _training_player_status(status: str) -> str:
    """Текст статуса заявки/записи для игрока."""
    if status == "pending":
        return "Заявка на занятие отправлена."
    if status in {"booked", "promoted"}:
        return "Вы записаны."
    if status == "waitlist":
        return (
            "Вы в листе ожидания. Когда появится место,\n"
            "статус записи обновится."
        )
    if status == "rejected":
        return "Заявка на занятие отклонена — к сожалению, мест нет."
    if status == "cancelled":
        return "Тренер снял вас с тренировки."
    if status == "deleted":
        return "Тренировка отменена."
    return "Запись обновлена."


def _training_personal_text(
    training: aiosqlite.Row,
    participants: list[aiosqlite.Row],
    status: str,
    coach_name: str = "",
) -> str:
    """Личное сообщение игроку: статус заявки и актуальный состав."""
    booked = [p for p in participants if _row_status(p) == "booked"]
    lines = [
        _training_player_status(status),
        "",
        _training_player_header(training, coach_name),
        _training_datetime(training),
        "Записаны:",
    ]
    if booked:
        _append_numbered_names(lines, booked)
    else:
        lines.append("Пока никто не записан")
    return "\n".join(lines)


def _training_end_at(training: aiosqlite.Row) -> int:
    return int(training["start_at"]) + int(training["duration_min"]) * 60


def _training_delete_at(training: aiosqlite.Row) -> int:
    """Через 4 часа после окончания занятия."""
    return _training_end_at(training) + 4 * 3600


def _needs_preliminary(training: aiosqlite.Row, now: int) -> bool:
    """
    Нужно ли раннее сообщение с заменой за день до старта.

    Ориентир — 2 дня, плюс страховка на лимит Telegram: финальное
    сообщение должно успеть удалиться в пределах 48 часов.
    """
    return (
        int(training["start_at"]) - now >= 2 * 86400
        or _training_delete_at(training) - now > 47 * 3600
    )


def _training_booked_message_text(
    training: aiosqlite.Row,
    participants: list[aiosqlite.Row],
    coach_name: str,
    phase: str,
) -> str:
    """Подтверждение записи: полный состав и пометка об удалении."""
    booked = [p for p in participants if _row_status(p) == "booked"]
    lines = [
        "Вы записаны.",
        "",
        _training_player_header(training, coach_name),
        _training_datetime(training),
        "Записаны:",
    ]
    if booked:
        _append_numbered_names(lines, booked)
    else:
        lines.append("Пока никто не записан")
    if phase == "preliminary":
        lines.extend([
            "",
            "<i>Это сообщение будет удалено.",
            "Актуальную информацию пришлём за день до занятия.</i>",
        ])
    else:
        lines.extend([
            "",
            "<i>Это сообщение будет автоматически удалено",
            "через 4 часа после окончания занятия.</i>",
        ])
    return "\n".join(lines)


def _training_waitlist_text(
    training: aiosqlite.Row, coach_name: str
) -> str:
    return (
        f"{_training_player_status('waitlist')}\n\n"
        f"{_training_player_header(training, coach_name)}\n"
        f"{_training_datetime(training)}"
    )


def _training_rejected_text(
    training: aiosqlite.Row, coach_name: str
) -> str:
    return (
        f"{_training_player_status('rejected')}\n\n"
        f"{_training_player_header(training, coach_name)}\n"
        f"{_training_datetime(training)}\n\n"
        "<i>Это сообщение будет автоматически очищено.</i>"
    )


def _pending_booking_keyboard(
    pending: list[aiosqlite.Row], training_id: int
) -> InlineKeyboardMarkup:
    if not pending:
        return InlineKeyboardMarkup(inline_keyboard=[])
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text=f"Открыть заявки · {len(pending)}",
                web_app=WebAppInfo(url=bot_module._coach_training_url(training_id)),
            )
        ]]
    )


_STATUS_NOTIFICATION_KINDS = (
    "training_booked",
    "training_waitlist",
    "training_rejected",
    "training_reminder",
    "training_vacancy",
)


async def _delete_notification_row(row: aiosqlite.Row) -> None:
    """Удаляет сообщение в Telegram и запись о нём; ошибки не фатальны."""
    message_id = int(row["message_id"] or 0)
    if message_id:
        try:
            await app.state.bot.delete_message(
                int(row["chat_id"]), message_id
            )
        except Exception as exc:
            if _is_transient_delete_error(exc):
                return
            logger.info(
                "Не удалось удалить сообщение %s", row["chat_id"], exc_info=True
            )
    await db.delete_event_notification_by_id(int(row["id"]))


async def _edit_notification_row(row: aiosqlite.Row, text: str) -> None:
    """Тихо обновляет текст уже отправленного сообщения."""
    message_id = int(row["message_id"] or 0)
    if message_id:
        try:
            await app.state.bot.edit_message_text(
                text=text,
                chat_id=int(row["chat_id"]),
                message_id=message_id,
            )
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                logger.info(
                    "Не удалось обновить сообщение %s",
                    row["chat_id"],
                    exc_info=True,
                )
    await db.update_event_notification_text(
        str(row["kind"]),
        int(row["entity_id"]),
        int(row["chat_id"]),
        int(row["user_id"]),
        text,
    )


async def _delete_training_status_messages(training_id: int) -> None:
    rows = await db.list_event_notifications_for_training(training_id)
    for row in rows:
        if row["kind"] in _STATUS_NOTIFICATION_KINDS or row["kind"] == "training_request":
            await _delete_notification_row(row)


async def _send_new_event_message(
    kind: str,
    training_id: int,
    chat_id: int,
    text: str,
    *,
    delete_at: int,
    phase: str,
    sent_at: int,
    final_at: int | None = None,
) -> int:
    """Отправляет новое сообщение и сохраняет его таймер."""
    try:
        sent = await app.state.bot.send_message(chat_id, text)
    except TelegramForbiddenError:
        if phase == 'vacancy':
            return -1
        logger.info("Пользователь недоступен для уведомления %s", chat_id)
        return 0
    except Exception:
        logger.info("Не удалось отправить уведомление %s", chat_id, exc_info=True)
        return 0
    message_id = int(getattr(sent, "message_id", 0) or 0)
    await db.save_event_notification(
        kind,
        training_id,
        chat_id,
        chat_id,
        message_id,
        text,
        delete_at=delete_at,
        phase=phase,
        sent_at=sent_at,
        final_at=final_at,
    )
    return message_id


async def _send_final_enrollment(
    training: aiosqlite.Row,
    row: aiosqlite.Row,
    participants: list[aiosqlite.Row],
    coach_name: str,
    now: int,
) -> bool:
    """Заменяет предварительное подтверждение финальным."""
    user_id = int(row["user_id"])
    if not await _notifications_allowed(user_id, "trainings"):
        await _delete_notification_row(row)
        return False
    text = _training_booked_message_text(
        training, participants, coach_name, "final"
    )
    try:
        sent = await app.state.bot.send_message(user_id, text)
    except Exception:
        logger.info(
            "Не удалось отправить финальное подтверждение %s",
            user_id,
            exc_info=True,
        )
        return False
    message_id = int(getattr(sent, "message_id", 0) or 0)
    old_message_id = int(row["message_id"] or 0)
    if old_message_id:
        try:
            await app.state.bot.delete_message(user_id, old_message_id)
        except Exception:
            logger.info(
                "Не удалось удалить предварительное сообщение %s",
                user_id,
                exc_info=True,
            )
    await db.save_event_notification(
        "training_booked",
        int(row["entity_id"]),
        user_id,
        user_id,
        message_id,
        text,
        delete_at=_training_delete_at(training),
        phase="final",
        sent_at=now,
        final_at=None,
    )
    return True


async def _ensure_training_status_message(
    training: aiosqlite.Row,
    user_id: int,
    status: str,
    participants: list[aiosqlite.Row],
    coach_name: str,
    now: int,
) -> None:
    """Создаёт/обновляет отдельное уведомление о статусе записи."""
    rows = await db.list_event_notifications_for_player(training["id"], user_id)
    by_kind = {row["kind"]: row for row in rows}

    if int(training["start_at"]) <= now:
        for kind in _STATUS_NOTIFICATION_KINDS:
            row = by_kind.get(kind)
            if row is not None:
                await _delete_notification_row(row)
        return

    if status in {"booked", "promoted"}:
        for kind in ("training_waitlist", "training_rejected"):
            row = by_kind.get(kind)
            if row is not None:
                await _delete_notification_row(row)
        existing = by_kind.get("training_booked")
        if existing is not None:
            phase = str(existing["phase"] or "final")
            final_at = int(existing["final_at"] or 0)
            if phase == "preliminary" and final_at and final_at <= now:
                await _send_final_enrollment(
                    training, existing, participants, coach_name, now
                )
            elif existing["message_id"]:
                text = _training_booked_message_text(
                    training, participants, coach_name, phase
                )
                await db.update_event_notification_text(
                    "training_booked", training["id"], user_id, user_id, text
                )
            return
        if not await _notifications_allowed(user_id, "trainings"):
            return
        if _needs_preliminary(training, now):
            final_at = int(training["start_at"]) - 86400
            await _send_new_event_message(
                "training_booked",
                training["id"],
                user_id,
                _training_booked_message_text(
                    training, participants, coach_name, "preliminary"
                ),
                delete_at=min(now + 86400, final_at),
                phase="preliminary",
                sent_at=now,
                final_at=final_at,
            )
        else:
            await _send_new_event_message(
                "training_booked",
                training["id"],
                user_id,
                _training_booked_message_text(
                    training, participants, coach_name, "final"
                ),
                delete_at=_training_delete_at(training),
                phase="final",
                sent_at=now,
            )
        return

    if status == "waitlist":
        for kind in ("training_booked", "training_rejected"):
            row = by_kind.get(kind)
            if row is not None:
                await _delete_notification_row(row)
        if by_kind.get("training_waitlist") is not None and by_kind[
            "training_waitlist"
        ]["message_id"]:
            return
        if not await _notifications_allowed(user_id, "trainings"):
            return
        await _send_new_event_message(
            "training_waitlist",
            training["id"],
            user_id,
            _training_waitlist_text(training, coach_name),
            delete_at=min(_training_delete_at(training), now + 47 * 3600),
            phase="status",
            sent_at=now,
        )
        return

    if status == "rejected":
        for kind in ("training_booked", "training_waitlist"):
            row = by_kind.get(kind)
            if row is not None:
                await _delete_notification_row(row)
        if by_kind.get("training_rejected") is not None and by_kind[
            "training_rejected"
        ]["message_id"]:
            return
        if not await _notifications_allowed(user_id, "trainings"):
            return
        await _send_new_event_message(
            "training_rejected",
            training["id"],
            user_id,
            _training_rejected_text(training, coach_name),
            delete_at=min(_training_delete_at(training), now + 47 * 3600),
            phase="status",
            sent_at=now,
        )
        return

    # pending / cancelled / deleted: отдельные статусные сообщения больше не нужны
    for kind in _STATUS_NOTIFICATION_KINDS:
        row = by_kind.get(kind)
        if row is not None:
            await _delete_notification_row(row)


async def _refresh_training_messages(
    training: aiosqlite.Row,
    participants: list[aiosqlite.Row],
    coach_name: str,
) -> None:
    """Тихо обновляет составы в уже отправленных сообщениях."""
    full = await db.get_participants_full(training["id"])
    status_by_user = {
        int(p["telegram_id"]): str(p["status"]) for p in full
    }
    rows = await db.list_event_notifications_for_training(training["id"])
    for row in rows:
        kind = str(row["kind"])
        user_id = int(row["user_id"])
        if kind == "training" and user_id:
            status = status_by_user.get(user_id)
            if status is None:
                continue
            text = _training_personal_text(
                training, participants, status, coach_name
            )
            await _edit_notification_row(row, text)
        elif kind == "training_waitlist" and status_by_user.get(user_id) == "waitlist":
            await _edit_notification_row(row, _training_waitlist_text(training, coach_name))
        elif kind == "training_rejected" and status_by_user.get(user_id) == "rejected":
            await _edit_notification_row(row, _training_rejected_text(training, coach_name))
        elif kind == "training_reminder" and status_by_user.get(user_id) == "booked":
            await _edit_notification_row(row, bot_module.format_training_reminder(training))
        elif kind == "training_booked":
            if status_by_user.get(user_id) != "booked":
                continue
            phase = str(row["phase"] or "final")
            if phase == "preliminary" and not row["message_id"]:
                continue
            text = _training_booked_message_text(
                training, participants, coach_name, phase
            )
            await _edit_notification_row(row, text)


_training_request_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _training_request_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    if loop not in _training_request_locks:
        _training_request_locks[loop] = asyncio.Lock()
    return _training_request_locks[loop]


async def _remove_training_request_alerts(training_id: int, user_id: int) -> None:
    """Удаляет уведомления о заявке; при временном сбое удаление повторится."""
    async with _training_request_lock():
        await db.expire_training_request_notifications(training_id, user_id)
        rows = await db.list_event_notifications_for_training(training_id)
        for row in rows:
            if row["kind"] == "training_request" and row["user_id"] == user_id:
                await _delete_notification_row(row)


async def _send_training_request_alert(
    recipient: int, training_id: int, user_id: int, text: str,
) -> bool:
    """Отдельный push, связанный с заявкой и удаляемый после её решения."""
    try:
        async with _training_request_lock():
            booking = await db.get_booking(training_id, user_id)
            if booking is None or booking["status"] != "pending":
                return True
            existing = await db.get_event_notification(
                "training_request", training_id, recipient, user_id
            )
            if existing is not None and _row_value(existing, 'delete_at', None) is not None and int(existing['delete_at']) <= int(time.time()):
                await _delete_notification_row(existing)
                existing = await db.get_event_notification("training_request", training_id, recipient, user_id)
                if existing is not None:
                    return False
            if existing is not None and existing["message_id"]:
                return True
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="Открыть заявки",
                    web_app=WebAppInfo(url=bot_module._coach_training_url(training_id)),
                )
            ]])
            await bot_module.send_temporary_notification(
                app.state.bot, recipient, text, kind="training_request",
                entity_id=training_id, user_id=user_id, reply_markup=keyboard,
            )
            return True
    except TelegramForbiddenError:
        logger.info("Тренер недоступен для уведомления о заявке")
        return True
    except Exception:
        logger.info("Не удалось отправить уведомление о заявке %s", recipient, exc_info=True)
        return False


async def _notify_training_event(
    training: aiosqlite.Row,
    user_id: int | None = None,
    status: str = "",
    actor_id: int | None = None,
) -> None:
    participants = await db.get_participants(training["id"])
    if sum(_row_status(p) == "booked" for p in participants) >= int(training["capacity"]) or any(
        _row_status(p) == "waitlist" or (_row_status(p) == "pending" and _row_value(p, "position", 0) > 0)
        for p in participants
    ):
        await db.expire_event_notifications("training_vacancy", int(training["id"]))
    pending = [p for p in participants if _row_status(p) == "pending"]
    coach_name = await _training_coach_name(training)
    now = int(time.time())
    summary = _training_participants_text(training, participants, coach_name)
    keyboard = _pending_booking_keyboard(pending, int(training["id"])) if pending else None
    if user_id is not None and not status:
        status = next(
            (p["status"] for p in participants if p["telegram_id"] == user_id),
            "cancelled",
        )
    if user_id is not None:
        actual = next((p["status"] for p in participants if p["telegram_id"] == user_id), None)
        if status in {"pending", "waitlist", "booked", "promoted"} and actual != ("booked" if status == "promoted" else status):
            return
        if status != "pending":
            await _remove_training_request_alerts(int(training["id"]), user_id)
    actor_name = (
        await _training_actor_name(actor_id, participants)
        if actor_id is not None
        else ""
    )
    if user_id is not None:
        if status in {"booked", "promoted"}:
            _spawn(_notify_training_tournament_player(int(training["id"]), user_id))
        else:
            await db.expire_event_notifications("training_tournament", training["id"], user_id)
            await db.expire_event_notifications("training_tournament_final", training["id"], user_id)
        if status not in {"booked", "promoted"}:
            await db.expire_event_notifications("training_reminder", training["id"], user_id)
        await _ensure_training_status_message(
            training, user_id, status, participants, coach_name, now
        )
        if await _notifications_allowed(user_id, "trainings"):
            delivery = await _send_event_notification(
                "training",
                training["id"],
                user_id,
                user_id,
                _training_personal_text(
                    training, participants, status, coach_name
                ),
            )
            # Для решений тренера отдельный push уже отправил статус выше.
            if (
                delivery == "edited"
                and user_id != actor_id
                and status == "cancelled"
            ):
                await _send_user_message(
                    user_id,
                    _training_player_alert_text(training, coach_name, status),
                )
    await _refresh_training_messages(training, participants, coach_name)

    recipients: list[int] = []
    creator = _row_value(training, "created_by", None)
    if creator:
        recipients.append(int(creator))
    for coauthor in await db.list_event_coauthors("training", training["id"]):
        coauthor_id = int(coauthor["telegram_id"])
        if coauthor_id not in recipients:
            recipients.append(coauthor_id)
    for recipient in recipients:
        if not await _notifications_allowed(recipient, "trainings"):
            continue
        delivery = await _send_event_notification(
            "training",
            training["id"],
            recipient,
            0,
            summary,
            reply_markup=keyboard or InlineKeyboardMarkup(inline_keyboard=[]),
        )
        # Правка сообщения не даёт push в Telegram. Для заявок/очереди/отмены
        # сводка может не измениться, поэтому шлём отдельный алерт всегда.
        should_alert = delivery == "edited" or status in {
            "pending",
            "waitlist",
            "cancelled",
            "rejected",
        }
        if should_alert and actor_id is not None and recipient != actor_id:
            alert_text = _training_alert_text(
                training, coach_name, status or "booked", actor_name
            )
            if status == "pending" and user_id is not None:
                await _send_training_request_alert(
                    recipient, int(training["id"]), user_id, alert_text
                )
            else:
                await _send_user_message(recipient, alert_text, reply_markup=keyboard)


async def _notify_training_tournament_player(
    training_id: int, user_id: int, image_cache: dict[int, bytes] | None = None,
) -> bool:
    """Отправляет одну актуальную ссылку подтверждённому участнику."""
    async with _training_request_lock():
        training = await db.get_training(training_id)
        tournament = await db.get_training_tournament(training_id)
        booking = await db.get_booking(training_id, user_id)
        now = int(time.time())
        if (training is None or training["deleted_at"] or tournament is None
                or not tournament["started"] or booking is None or booking["status"] != "booked"
                or _training_delete_at(training) <= now
                or not await _notifications_allowed(user_id, "trainings")):
            return True
        existing = await db.get_event_notification("training_tournament", training_id, user_id, user_id)
        if existing is not None and (existing["delete_at"] or 0) <= now:
            await _delete_notification_row(existing)
            if await db.get_event_notification("training_tournament", training_id, user_id, user_id) is not None:
                return False
            existing = None
        coach_name = await _training_coach_name(training)
        state = json.loads(tournament["state_json"])
        heading = _training_player_header(training, coach_name) + "\n" + _training_datetime(training)
        text = tournament_summary.message(state, heading)
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Открыть сетку", web_app=WebAppInfo(
                url=bot_module._training_tournament_url(training_id)))
        ]])
        try:
            if existing is not None and existing["message_id"]:
                if existing["text"] != text:
                    await app.state.bot.edit_message_text(
                        text=text, chat_id=user_id, message_id=existing["message_id"], reply_markup=keyboard,
                    )
                    await db.update_event_notification_text("training_tournament", training_id, user_id, user_id, text)
            else:
                await bot_module.send_temporary_notification(
                    app.state.bot, user_id, text, kind="training_tournament", entity_id=training_id,
                    user_id=user_id, delete_at=min(_training_delete_at(training), now + 86400),
                    reply_markup=keyboard,
                )
            if state.get("finished"):
                final = await db.get_event_notification("training_tournament_final", training_id, user_id, user_id)
                if final is None:
                    revision = int(tournament["revision"])
                    picture = image_cache.get(revision) if image_cache is not None else None
                    if picture is None:
                        picture = await asyncio.to_thread(tournament_summary.image, state)
                        if image_cache is not None:
                            image_cache[revision] = picture
                    sent = await app.state.bot.send_photo(
                        user_id, BufferedInputFile(picture, filename="standings.png"),
                        caption="Итоговая таблица турнира", reply_markup=keyboard,
                    )
                    message_id = int(getattr(sent, "message_id", 0) or 0)
                    if message_id:
                        await db.save_event_notification(
                            "training_tournament_final", training_id, user_id, user_id,
                            message_id, "Итоговая таблица турнира",
                            delete_at=min(_training_delete_at(training), now + 86400),
                        )
            current_training = await db.get_training(training_id)
            current_tournament = await db.get_training_tournament(training_id)
            current_booking = await db.get_booking(training_id, user_id)
            if (current_training is None or current_training["deleted_at"] or current_tournament is None
                    or not current_tournament["started"] or current_booking is None
                    or current_booking["status"] != "booked"):
                await db.expire_event_notifications("training_tournament", training_id, user_id)
                await db.expire_event_notifications("training_tournament_final", training_id, user_id)
            return True
        except TelegramForbiddenError:
            logger.info("Пользователь недоступен для уведомления о сетке")
            return True
        except Exception:
            logger.info("Не удалось отправить уведомление о сетке", exc_info=True)
            return False


async def _notify_training_tournament(training_id: int) -> bool:
    image_cache: dict[int, bytes] = {}
    successful = True
    for participant in await db.get_participants(training_id):
        if participant["status"] == "booked" and not await _notify_training_tournament_player(training_id, int(participant["telegram_id"]), image_cache):
            successful = False
    return successful


_tournament_job_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


async def _drain_tournament_notification_jobs() -> None:
    """Повторяет актуальные обновления; старая версия не удаляет новую задачу."""
    loop = asyncio.get_running_loop()
    lock = _tournament_job_locks.setdefault(loop, asyncio.Lock())
    async with lock:
        for job in await db.list_tournament_notification_jobs():
            training_id, revision = int(job['training_id']), int(job['revision'])
            try:
                if await _notify_training_tournament(training_id):
                    await db.complete_tournament_notification_job(training_id, revision)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('Ошибка доставки обновления турнира %s', training_id)


_vacancy_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


async def _notify_training_vacancy(training: aiosqlite.Row, excluded_user: int) -> bool:
    loop = asyncio.get_running_loop()
    async with _vacancy_locks.setdefault(loop, asyncio.Lock()):
        return await _send_training_vacancy(training, excluded_user)


async def _send_training_vacancy(training: aiosqlite.Row, excluded_user: int) -> bool:
    """Сообщает о месте игрокам того же уровня, когда очередь пуста."""
    training_id = int(training["id"])
    candidates = await db.training_vacancy_recipients(training_id, excluded_user)
    coach_name = await _training_coach_name(training)
    successful = True
    for candidate in candidates:
        recipient = int(candidate["telegram_id"])
        # Состояние могло измениться во время отправки предыдущего сообщения.
        current = await db.training_vacancy_recipients(training_id, excluded_user)
        if not any(int(row["telegram_id"]) == recipient for row in current):
            continue
        existing = await db.get_event_notification("training_vacancy", training_id, recipient, recipient)
        if existing is not None and existing["message_id"]:
            continue
        now = int(time.time())
        sent = await _send_new_event_message(
            "training_vacancy", training_id, recipient,
            "Освободилось место на занятии. Откройте расписание, чтобы подать заявку.\n\n"
            + _training_player_header(training, coach_name) + "\n" + _training_datetime(training),
            delete_at=min(int(training["start_at"]), now + 86400), phase="vacancy", sent_at=now,
        )
        if sent == 0:
            successful = False
        if not await db.training_vacancy_recipients(training_id, excluded_user):
            await db.expire_event_notifications("training_vacancy", training_id)
            break
    return successful


_training_job_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


async def _deliver_training_request_job(training: aiosqlite.Row, user_id: int) -> bool:
    booking = await db.get_booking(int(training['id']), user_id)
    if booking is None or booking['status'] != 'pending':
        return True
    participants = await db.get_participants(int(training['id']))
    coach_name = await _training_coach_name(training)
    actor_name = await _training_actor_name(user_id, participants)
    text = _training_alert_text(training, coach_name, 'pending', actor_name)
    recipients = {int(row['telegram_id']) for row in await db.list_event_coauthors('training', int(training['id']))}
    if training['created_by']:
        recipients.add(int(training['created_by']))
    successful = True
    for recipient in recipients:
        if (recipient != user_id and await _notifications_allowed(recipient, 'trainings')
                and not await _send_training_request_alert(recipient, int(training['id']), user_id, text)):
            successful = False
    return successful


async def _drain_training_notification_jobs() -> None:
    loop = asyncio.get_running_loop()
    async with _training_job_locks.setdefault(loop, asyncio.Lock()):
        for job in await db.list_training_notification_jobs():
            kind, training_id, user_id, revision = job['kind'], int(job['training_id']), int(job['user_id']), int(job['revision'])
            try:
                training = await db.get_training(training_id)
                if training is None or training['deleted_at'] or training['start_at'] <= int(time.time()):
                    delivered = True
                elif kind == 'request':
                    delivered = await _deliver_training_request_job(training, user_id)
                elif kind == 'vacancy':
                    delivered = await _notify_training_vacancy(training, user_id)
                else:
                    logger.error('Неизвестный тип уведомления %s', kind)
                    continue
                if delivered:
                    await db.complete_training_notification_job(kind, training_id, user_id, revision)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('Ошибка доставки уведомления занятия %s', training_id)


async def _notify_promoted(user_id: int, training: aiosqlite.Row) -> None:
    booking = await db.get_booking(training["id"], user_id)
    if booking is None:
        return
    status = "pending" if booking["status"] == "pending" else "promoted"
    await _notify_training_event(training, user_id, status, actor_id=user_id)


async def _notify_participant_removed(
    user_id: int, training: aiosqlite.Row, actor_id: int | None = None
) -> None:
    await _notify_training_event(
        training, user_id, "cancelled", actor_id=actor_id
    )


async def _notify_participant_restored(
    user_id: int,
    training: aiosqlite.Row,
    status: str,
    actor_id: int | None = None,
) -> None:
    await _notify_training_event(
        training, user_id, status, actor_id=actor_id
    )


async def _notify_training_deleted(training: aiosqlite.Row) -> None:
    fresh = await db.get_training(training["id"])
    if fresh is not None:
        training = fresh
    participants = await db.get_participants(training["id"])
    coach_name = await _training_coach_name(training)
    await _delete_training_status_messages(training["id"])
    await db.expire_event_notifications("training_tournament", training["id"])
    await db.expire_event_notifications("training_tournament_final", training["id"])
    if training["created_by"] and await _notifications_allowed(
        training["created_by"], "trainings"
    ):
        await _send_event_notification(
            "training",
            training["id"],
            training["created_by"],
            0,
            _training_participants_text(training, participants, coach_name),
        )
    for row in participants:
        if not await _notifications_allowed(row["telegram_id"], "trainings"):
            continue
        delivery = await _send_event_notification(
            "training",
            training["id"],
            row["telegram_id"],
            row["telegram_id"],
            _training_personal_text(
                training, participants, "deleted", coach_name
            ),
        )
        if delivery == "edited":
            await _send_user_message(
                row["telegram_id"],
                _training_player_alert_text(training, coach_name, "deleted"),
            )


async def _notify_training_restored(training: aiosqlite.Row) -> None:
    """Возвращает тренеру и игрокам актуальные сообщения после восстановления."""
    fresh = await db.get_training(training["id"])
    if fresh is not None:
        training = fresh
    participants = await db.get_participants(training["id"])
    coach_name = await _training_coach_name(training)
    now = int(time.time())
    await _notify_training_event(training, None)
    for row in participants:
        if _row_status(row) == "booked":
            await _ensure_training_status_message(
                training,
                int(row["telegram_id"]),
                "booked",
                participants,
                coach_name,
                now,
            )
    await _refresh_training_messages(training, participants, coach_name)


def _is_transient_delete_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(
        marker in text
        for marker in ("timeout", "timed out", "too many requests",
                       "network", "connection")
    )


async def _process_due_deletions(now: int) -> None:
    for row in await db.list_due_event_notifications(now):
        kind = str(row["kind"])
        phase = str(row["phase"] or "")
        final_at = int(row["final_at"] or 0)
        if kind == "training_booked" and phase == "preliminary" and final_at:
            if final_at <= now:
                # Финальное сообщение отправит отдельный обработчик.
                continue
            message_id = int(row["message_id"] or 0)
            if message_id:
                try:
                    await app.state.bot.delete_message(
                        int(row["chat_id"]), message_id
                    )
                except Exception as exc:
                    if _is_transient_delete_error(exc):
                        continue
                    logger.info(
                        "Не удалось удалить предварительное сообщение %s",
                        row["chat_id"],
                        exc_info=True,
                    )
            await db.clear_event_notification_message(int(row["id"]))
            continue

        message_id = int(row["message_id"] or 0)
        if message_id:
            try:
                await app.state.bot.delete_message(
                    int(row["chat_id"]), message_id
                )
            except Exception as exc:
                if _is_transient_delete_error(exc):
                    continue
                logger.info(
                    "Не удалось удалить сообщение %s",
                    row["chat_id"],
                    exc_info=True,
                )
        await db.delete_event_notification_by_id(int(row["id"]))


async def _process_due_final_enrollments(now: int) -> None:
    for row in await db.list_due_final_enrollments(now):
        training = await db.get_training(int(row["entity_id"]))
        if training is None or training["deleted_at"]:
            await db.delete_event_notification_by_id(int(row["id"]))
            continue
        participants = await db.get_participants(training["id"])
        coach_name = await _training_coach_name(training)
        await _send_final_enrollment(
            training, row, participants, coach_name, now
        )


async def _cleanup_stale_preliminary(now: int) -> None:
    for row in await db.list_stale_preliminary_enrollments(now):
        await _delete_notification_row(row)


async def _training_notifications_loop(interval_seconds: int = 60) -> None:
    """Удаляет устаревшие сообщения и заменяет предварительные финальными."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            now = int(time.time())
            await _process_due_deletions(now)
            await _process_due_final_enrollments(now)
            await _cleanup_stale_preliminary(now)
            await _drain_tournament_notification_jobs()
            await _drain_training_notification_jobs()
            await _refresh_existing_match_feeds(now)
            for inline_match in await db.list_recent_inline_match_ids(now - 86400):
                await _refresh_match_inline(int(inline_match["id"]))
            for training_id, user_id in await db.reconcile_full_training_waitlists():
                training = await db.get_training(training_id)
                if training is not None:
                    await _notify_training_event(training, user_id, "waitlist")
        except asyncio.CancelledError:
            logger.info("Планировщик уведомлений остановлен.")
            raise
        except Exception:
            logger.exception("Ошибка в планировщике уведомлений")


def _match_participants_text(match: aiosqlite.Row, players: list[aiosqlite.Row]) -> str:
    names = ", ".join(
        html.escape(participant_identity(p)["first_name"]) for p in players[:25]
    )
    if len(players) > 25:
        names += "…"
    start = _local_time(match["start_at"])
    lines = [
        f"🏸 <b>{html.escape(match['title'] or 'Матч')}</b>",
        f"📅 {start.strftime('%d.%m.%Y в %H:%M')}",
        f"👥 {len(players)}/{match['max_players']}",
    ]
    if match["location"]:
        lines.append(f"📍 {html.escape(match['location'])}")
    if names:
        lines.append(names)
    if match["deleted_at"]:
        lines.append("❌ Матч отменён")
    return "\n".join(lines)


def _match_personal_text(match: aiosqlite.Row, status: str) -> str:
    header = (
        f"🏸 <b>{html.escape(match['title'] or 'Матч')}</b>\n"
        f"📅 {_local_time(match['start_at']).strftime('%d.%m.%Y в %H:%M')}"
    )
    if status == "left":
        return "Вы вышли из матча.\n\n" + header
    if status == "deleted":
        return "Матч отменён организатором.\n\n" + header
    if status == "pending":
        return "📝 Заявка на матч отправлена организатору.\n\n" + header
    if status == "rejected":
        return "К сожалению, заявка на матч отклонена.\n\n" + header
    if status == "waitlist":
        return "⏳ Вы в листе ожидания матча.\n\n" + header
    return "✅ Вы присоединились к матчу.\n\n" + header


def _match_update_text(
    match: aiosqlite.Row,
    players: list[aiosqlite.Row],
    status: str = "updated",
) -> str:
    """Одна карточка матча для участников: статус + актуальный состав."""
    if status == "joined":
        prefix = "✅ Вы присоединились к матчу."
    elif status == "left":
        prefix = "Вы вышли из матча."
    elif status == "deleted":
        prefix = "Матч отменён организатором."
    else:
        prefix = "🏸 Обновление матча."
    return prefix + "\n\n" + _match_participants_text(match, players)


def _match_request_keyboard(pending_count: int) -> InlineKeyboardMarkup:
    if not pending_count:
        return InlineKeyboardMarkup(inline_keyboard=[])
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text=f"Открыть заявки · {pending_count}",
                web_app=WebAppInfo(url=bot_module._web_app_url()),
            )
        ]]
    )


async def _refresh_match_inline(match_id: int) -> None:
    try:
        from .inline_match import refresh
        await refresh(app.state.bot, match_id)
    except Exception:
        logger.exception("Не удалось обновить карточки матча %s", match_id)


async def _notify_match_request(match: aiosqlite.Row, user_id: int) -> None:
    """Заявка на матч: организатор видит её в приложении, игрок — статус."""
    await _refresh_match_inline(match["id"])
    players = await db.get_match_players(match["id"])
    booked = [p for p in players if _row_status(p) == "booked"]
    pending = [p for p in players if _row_status(p) == "pending"]
    text = _match_participants_text(match, booked)
    if pending:
        text += f"\n📝 Заявок: {len(pending)}"
    kwargs = (
        {"reply_markup": _match_request_keyboard(len(pending))}
        if pending else {}
    )
    if match["created_by"] and await _notifications_allowed(
        match["created_by"], "matches"
    ):
        await _send_event_notification(
            "match",
            match["id"],
            match["created_by"],
            0,
            text,
            **kwargs,
        )
    for coauthor in await db.list_event_coauthors("match", match["id"]):
        coauthor_id = int(coauthor["telegram_id"])
        if coauthor_id == match["created_by"]:
            continue
        if not await _notifications_allowed(coauthor_id, "matches"):
            continue
        await _send_event_notification(
            "match",
            match["id"],
            coauthor_id,
            0,
            text,
            **kwargs,
        )
    if user_id != match["created_by"] and await _notifications_allowed(
        user_id, "matches"
    ):
        await _send_event_notification(
            "match",
            match["id"],
            user_id,
            user_id,
            _match_personal_text(match, "pending"),
        )


async def _expire_match_announcement(match_id: int, user_id: int | None = None) -> None:
    try:
        await db.expire_event_notifications("match_announcement", match_id, user_id)
    except Exception:
        logger.exception("Не удалось удалить неактуальное уведомление матча %s", match_id)


async def _notify_match_event(
    match: aiosqlite.Row, user_id: int | None = None, status: str = "joined"
) -> None:
    await _refresh_match_inline(match["id"])
    players = await db.get_match_players(match["id"])
    booked = [p for p in players if _row_status(p) == "booked"]
    pending = [p for p in players if _row_status(p) == "pending"]
    if len(booked) >= int(match["max_players"]):
        await _expire_match_announcement(match["id"])
    elif user_id is not None and status in {"joined", "pending", "promoted"}:
        await _expire_match_announcement(match["id"], user_id)
    text = _match_participants_text(match, booked)
    if pending:
        text += f"\n📝 Заявок: {len(pending)}"
    kwargs = (
        {"reply_markup": _match_request_keyboard(len(pending))}
        if pending else {}
    )

    if match["created_by"] and await _notifications_allowed(
        match["created_by"], "matches"
    ):
        await _send_event_notification(
            "match",
            match["id"],
            match["created_by"],
            0,
            text,
            **kwargs,
        )
    for coauthor in await db.list_event_coauthors("match", match["id"]):
        coauthor_id = int(coauthor["telegram_id"])
        if coauthor_id == match["created_by"]:
            continue
        if not await _notifications_allowed(coauthor_id, "matches"):
            continue
        await _send_event_notification(
            "match",
            match["id"],
            coauthor_id,
            0,
            text,
            **kwargs,
        )

    # Все подтверждённые участники видят актуальный состав в одном
    # редактируемом сообщении на матч.
    for player in booked:
        player_id = int(player["telegram_id"])
        if player_id == match["created_by"] or player_id == user_id:
            continue
        if not await _notifications_allowed(player_id, "matches"):
            continue
        await _send_event_notification(
            "match",
            match["id"],
            player_id,
            player_id,
            _match_update_text(match, booked),
        )

    if (
        user_id is not None
        and user_id != match["created_by"]
        and await _notifications_allowed(user_id, "matches")
    ):
        if status in {"joined", "left"}:
            text = _match_update_text(match, booked, status)
        else:
            text = _match_personal_text(match, status)
        await _send_event_notification(
            "match",
            match["id"],
            user_id,
            user_id,
            text,
        )


def _match_feed_text(matches: list[aiosqlite.Row]) -> str:
    if not matches:
        return "🏸 Ближайших матчей пока нет."
    lines = ["🏸 <b>Ближайшие матчи</b>"]
    for match in matches[:10]:
        start = _local_time(match["start_at"])
        line = (
            f"• {start.strftime('%d.%m в %H:%M')} — "
            f"{html.escape(match['title'] or 'Матч')}"
        )
        if match["location"]:
            line += f" · {html.escape(match['location'])}"
        lines.append(line)
    return "\n".join(lines)


async def _refresh_existing_match_feeds(now: int) -> None:
    """Обновляет существующие ленты при наступлении времени матча."""
    records = await db.list_match_feed_notifications()
    if not records:
        return
    matches = await db.list_upcoming_matches(now, now + 30 * 86400)
    text = _match_feed_text(matches)
    for row in records:
        if not matches or not await _notifications_allowed(int(row["chat_id"]), "matches"):
            await _delete_notification_row(row)
        elif row["text"] != text:
            await _send_event_notification("match_feed", 0, int(row["chat_id"]), int(row["user_id"]), text)


async def _notify_match_feed(exclude_user_id: int | None = None) -> None:
    """Одна обновляемая лента матчей на каждого пользователя."""
    now = int(time.time())
    until = int((datetime.now(tz=settings.timezone) + timedelta(days=30)).timestamp())
    matches = await db.list_upcoming_matches(now, until)
    recipients = await db.list_match_feed_recipients()
    text = _match_feed_text(matches)
    for row in recipients:
        user_id = row["telegram_id"]
        if exclude_user_id is not None and user_id == exclude_user_id:
            continue
        await _send_event_notification(
            "match_feed", 0, user_id, user_id, text
        )


async def _notify_new_match(match: aiosqlite.Row) -> None:
    """Однократно сообщает о новом матче только подписанным игрокам."""
    from urllib.parse import urlsplit, urlunsplit

    url = urlsplit(bot_module._web_app_url())
    match_url = urlunsplit((url.scheme, url.netloc, url.path.rstrip("/") + "/match", url.query, url.fragment))
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Открыть матчи", web_app=WebAppInfo(url=match_url))
    ]])
    for recipient in await db.list_match_feed_recipients():
        user_id = int(recipient["telegram_id"])
        current = await db.get_match(match["id"])
        if current is None or current["deleted_at"] or current["start_at"] <= int(time.time()) or current["players_count"] >= current["max_players"]:
            break
        if user_id == current["created_by"] or not await _notifications_allowed(user_id, "matches"):
            continue
        status = await db.get_match_player_status(current["id"], user_id)
        if status in {"booked", "pending", "waitlist"}:
            continue
        start = _local_time(current["start_at"])
        text = f"Новый матч: <b>{html.escape(current['title'] or 'Матч')}</b>\n{start:%d.%m · %H:%M}"
        if current["location"]:
            text += f"\n{html.escape(current['location'])}"
        await _send_event_notification("match_announcement", current["id"], user_id, user_id, text, reply_markup=markup)
        # Состояние могло измениться, пока Telegram принимал сообщение.
        latest = await db.get_match(current["id"])
        if latest is None or latest["deleted_at"] or latest["start_at"] <= int(time.time()) or latest["players_count"] >= latest["max_players"]:
            await _expire_match_announcement(current["id"])
            break
        latest_status = await db.get_match_player_status(current["id"], user_id)
        if latest_status in {"booked", "pending", "waitlist"}:
            await _expire_match_announcement(current["id"], user_id)


async def _notify_match_deleted(match: aiosqlite.Row) -> None:
    await _expire_match_announcement(match["id"])
    await _refresh_match_inline(match["id"])
    players = await db.get_match_players(match["id"])
    if match["created_by"] and await _notifications_allowed(
        match["created_by"], "matches"
    ):
        await _send_event_notification(
            "match",
            match["id"],
            match["created_by"],
            0,
            _match_participants_text(match, players),
        )
    for row in players:
        if row["telegram_id"] != match["created_by"] and await _notifications_allowed(
            row["telegram_id"], "matches"
        ):
            await _send_event_notification(
                "match",
                match["id"],
                row["telegram_id"],
                row["telegram_id"],
                _match_personal_text(match, "deleted"),
            )


async def _notify_training_transferred(new_coach_id: int, training: aiosqlite.Row) -> None:
    if not await _notifications_allowed(new_coach_id, "trainings"):
        return
    await _send_user_message(
        new_coach_id,
        "Вам передали занятие.\n\n"
        f"🏸 {_training_brief(training)}",
    )


@app.get("/api/coach/trainings/{training_id}/coauthors")
async def api_training_coauthors(
    training_id: int, coach: Annotated[dict, Depends(require_coach)]
):
    training = await db.get_training(training_id)
    if training is None or training["deleted_at"]:
        return error_json("Тренировка не найдена", 404)
    rows = await db.list_event_coauthors("training", training_id)
    return {
        "ok": True,
        "can_manage": training["created_by"] == coach["telegram_id"],
        "coauthors": [
            {
                "telegram_id": r["telegram_id"],
                "first_name": r["first_name"] or "Тренер",
                "username": r["username"],
                "avatar_url": _avatar_url(
                    r["telegram_id"], real=True, file_id=_row_file_id(r)
                ),
            }
            for r in rows
        ],
    }


@app.post("/api/coach/trainings/{training_id}/coauthors")
async def api_add_training_coauthor(
    training_id: int,
    payload: CoauthorIn,
    coach: Annotated[dict, Depends(require_coach)],
):
    training = await db.get_training(training_id)
    if training is None or training["deleted_at"]:
        return error_json("Тренировка не найдена", 404)
    if training["created_by"] != coach["telegram_id"]:
        return error_json("Добавлять соавторов может только создатель.", 403)
    target = await _resolve_user_id(payload)
    if target is None:
        return error_json("Тренер не найден.", 404)
    if target == training["created_by"]:
        return error_json("Создатель уже управляет занятием.", 400)
    if not await db.is_coach_id(target):
        return error_json("Соавтором тренировки может быть только тренер.", 400)
    created = await db.add_event_coauthor(
        "training", training_id, target, coach["telegram_id"]
    )
    return {"ok": True, "created": created, "telegram_id": target}


@app.delete("/api/coach/trainings/{training_id}/coauthors/{user_id}")
async def api_remove_training_coauthor(
    training_id: int, user_id: int, coach: Annotated[dict, Depends(require_coach)]
):
    training = await db.get_training(training_id)
    if training is None or training["deleted_at"]:
        return error_json("Тренировка не найдена", 404)
    if training["created_by"] != coach["telegram_id"]:
        return error_json("Снимать соавторов может только создатель.", 403)
    removed = await db.remove_event_coauthor("training", training_id, user_id)
    return {"ok": True, "removed": removed}


@app.get("/api/matches/{match_id}/coauthors")
async def api_match_coauthors(
    match_id: int, user: Annotated[dict, Depends(current_user)]
):
    match = await db.get_match(match_id)
    if match is None or match["deleted_at"]:
        return error_json("Матч не найден", 404)
    rows = await db.list_event_coauthors("match", match_id)
    return {
        "ok": True,
        "can_manage": match["created_by"] == user["telegram_id"],
        "coauthors": [
            {
                "telegram_id": r["telegram_id"],
                "first_name": r["first_name"] or "Игрок",
                "username": r["username"],
                "avatar_url": _avatar_url(
                    r["telegram_id"], real=True, file_id=_row_file_id(r)
                ),
            }
            for r in rows
        ],
    }


@app.post("/api/matches/{match_id}/coauthors")
async def api_add_match_coauthor(
    match_id: int, payload: CoauthorIn, user: Annotated[dict, Depends(current_user)]
):
    match = await db.get_match(match_id)
    if match is None or match["deleted_at"]:
        return error_json("Матч не найден", 404)
    if match["created_by"] != user["telegram_id"]:
        return error_json("Добавлять соавторов может только организатор.", 403)
    target = await _resolve_user_id(payload)
    if target is None:
        return error_json("Игрок не найден. Попросите его запустить бота.", 404)
    if target == match["created_by"]:
        return error_json("Организатор уже управляет матчем.", 400)
    created = await db.add_event_coauthor(
        "match", match_id, target, user["telegram_id"]
    )
    return {"ok": True, "created": created, "telegram_id": target}


@app.delete("/api/matches/{match_id}/coauthors/{user_id}")
async def api_remove_match_coauthor(
    match_id: int, user_id: int, user: Annotated[dict, Depends(current_user)]
):
    match = await db.get_match(match_id)
    if match is None or match["deleted_at"]:
        return error_json("Матч не найден", 404)
    if match["created_by"] != user["telegram_id"]:
        return error_json("Снимать соавторов может только организатор.", 403)
    removed = await db.remove_event_coauthor("match", match_id, user_id)
    return {"ok": True, "removed": removed}


# --------------------------------------------------------------------------- #
# API: реестр тренеров, заявки, клубный просмотр и передача занятий
# --------------------------------------------------------------------------- #

@app.get("/api/coach/coaches")
async def api_list_coaches(coach: Annotated[dict, Depends(require_coach)]):
    """Реестр тренеров (доступен любому тренеру — для передачи занятий)."""
    rows = await db.list_coaches()
    return {
        "ok": True,
        "coaches": [
            {
                "telegram_id": r["telegram_id"],
                "first_name": r["first_name"] or "Тренер",
                "username": username_for_viewer(r, coach_view=True),
                "username_visible": bool(r["show_username"]),
                "avatar_url": _avatar_url(
                    r["telegram_id"], real=True, file_id=_row_file_id(r)
                ),
                "is_owner": r["telegram_id"] == settings.coach_telegram_id,
                "is_manager": bool(r["is_manager"]),
            }
            for r in rows
        ],
    }


@app.post("/api/coach/coaches")
async def api_add_coach(payload: CoachIn, manager: Annotated[dict, Depends(require_manager)]):
    """
    Добавляет тренера (владелец или менеджер). Принимает telegram_id или
    @username (если пользователь уже запускал бота).
    """
    try:
        tg_id = payload.telegram_id
        if tg_id is None and payload.username:
            found = await db.find_user_by_username(payload.username)
            if found is None:
                return error_json(
                    "Пользователь не найден. Попросите его сначала запустить бота (/start).", 404
                )
            tg_id = found["telegram_id"]
        if tg_id is None:
            return error_json("Укажите telegram_id или @username.", 422)
        if tg_id == manager["telegram_id"]:
            return error_json("Это ваш собственный аккаунт.", 400)

        created = await db.add_coach(tg_id, manager["telegram_id"])
        if created:
            await db.decide_application(tg_id, "approved", manager["telegram_id"])
            _spawn(_notify_new_coach(tg_id))

        return {"ok": True, "created": created, "telegram_id": tg_id}
    except Exception:
        logger.exception("Ошибка добавления тренера")
        return error_json("Внутренняя ошибка сервера", 500)


async def _notify_new_coach(tg_id: int) -> None:
    """Фоновое уведомление новому тренеру со ссылкой на Web App."""
    try:
        markup = None
        if settings.webhook_base_url:
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="Открыть расписание",
                    web_app=WebAppInfo(url=bot_module._web_app_url()),
                )
            ]])
        await bot_module.send_temporary_notification(
            app.state.bot, tg_id,
            "Вам выдан доступ тренера 🏸\nОткройте приложение — панель тренера будет в разделе «Расписание».",
            reply_markup=markup,
        )
    except Exception:
        logger.info("Не удалось уведомить нового тренера %s", tg_id, exc_info=True)


@app.delete("/api/coach/coaches/{telegram_id}")
async def api_remove_coach(telegram_id: int, manager: Annotated[dict, Depends(require_manager)]):
    """Снимает роль тренера (владельца снять нельзя)."""
    if telegram_id == settings.coach_telegram_id:
        return error_json("Нельзя снять владельца.", 400)
    await db.remove_coach(telegram_id)
    return {"ok": True}


@app.patch("/api/coach/coaches/{telegram_id}/manager")
async def api_set_manager(
    telegram_id: int,
    payload: ManagerIn,
    owner: Annotated[dict, Depends(require_owner)],
):
    """Выдаёт/снимает права менеджера (только владелец)."""
    if telegram_id == settings.coach_telegram_id:
        return error_json("Владелец и так управляет реестром.", 400)
    if not await db.is_coach_id(telegram_id):
        return error_json("Сначала добавьте тренера.", 404)
    await db.set_manager(telegram_id, payload.enabled)
    return {"ok": True}


# --------------------------------------------------------------------------- #
# API: заявки в тренеры
# --------------------------------------------------------------------------- #

@app.post("/api/coach/apply")
async def api_apply(payload: ApplyIn, user: Annotated[dict, Depends(current_user)]):
    """Заявка пользователя на роль тренера (идемпотентна)."""
    _apply_limiter.check(str(user["telegram_id"]))
    if user.get("is_coach"):
        return error_json("Вы уже тренер.", 400)
    await db.apply_for_coach(user["telegram_id"], (payload.message or "").strip()[:1000])
    applicant_name = (
        animal_identity(user["telegram_id"])["name"]
        if user.get("display_mode") == "animal"
        else (user["first_name"] or "Пользователь")
    )
    _spawn(_notify_managers_about_application(user["telegram_id"], applicant_name))
    return {"ok": True}


@app.get("/api/coach/apply")
async def api_apply_status(user: Annotated[dict, Depends(current_user)]):
    """Статус своей заявки (и являюсь ли тренером)."""
    row = await db.get_application(user["telegram_id"])
    return {
        "ok": True,
        "is_coach": bool(user.get("is_coach")),
        "application": (
            {"status": row["status"], "message": row["message"]} if row is not None else None
        ),
    }


@app.get("/api/coach/applications")
async def api_applications(manager: Annotated[dict, Depends(require_manager)]):
    """Ожидающие заявки (владелец или менеджер)."""
    rows = await db.list_applications("pending")
    return {
        "ok": True,
        "applications": [
            {
                "telegram_id": r["telegram_id"],
                **participant_identity(r),
                "username": username_for_viewer(r, coach_view=True),
                "username_visible": bool(r["show_username"]),
                "message": r["message"],
                "created_at": r["created_at"],
            }
            for r in rows
        ],
    }


@app.post("/api/coach/applications/{telegram_id}/approve")
async def api_approve_application(
    telegram_id: int, manager: Annotated[dict, Depends(require_manager)]
):
    application = await db.get_application(telegram_id)
    if application is None:
        return error_json("Заявка не найдена", 404)
    if application["status"] != "pending":
        return error_json("Заявка уже рассмотрена", 409)
    await db.add_coach(telegram_id, manager["telegram_id"])
    await db.decide_application(telegram_id, "approved", manager["telegram_id"])
    await db.expire_event_notifications("coach_application", telegram_id)
    _spawn(_notify_new_coach(telegram_id))
    return {"ok": True}


@app.post("/api/coach/applications/{telegram_id}/reject")
async def api_reject_application(
    telegram_id: int, manager: Annotated[dict, Depends(require_manager)]
):
    application = await db.get_application(telegram_id)
    if application is None:
        return error_json("Заявка не найдена", 404)
    if application["status"] != "pending":
        return error_json("Заявка уже рассмотрена", 409)
    await db.decide_application(telegram_id, "rejected", manager["telegram_id"])
    await db.expire_event_notifications("coach_application", telegram_id)
    _spawn(_notify_application_decision(telegram_id, approved=False))
    return {"ok": True}


async def _notify_application_decision(telegram_id: int, *, approved: bool) -> None:
    """Фоновое уведомление заявителю о решении по заявке (Web App)."""
    text = (
        "🎉 Ваша заявка одобрена! Откройте приложение — панель тренера будет в разделе «Расписание»."
        if approved
        else "Ваша заявка на тренера отклонена."
    )
    try:
        await bot_module.send_temporary_notification(app.state.bot, telegram_id, text)
    except Exception:
        logger.info(
            "Не удалось уведомить заявителя %s", telegram_id, exc_info=True
        )


async def _notify_managers_about_application(applicant_id: int, name: str) -> None:
    """Фоновая рассылка о новой заявке владельцу и менеджерам."""
    try:
        recipients = {settings.coach_telegram_id}
        recipients.update(r["telegram_id"] for r in await db.list_managers())
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Открыть заявки", web_app=WebAppInfo(url=bot_module._web_app_url())),
        ]])
        for rid in recipients:
            if not await _notifications_allowed(rid, "messages"):
                continue
            try:
                await _send_event_notification(
                    "coach_application", applicant_id, rid, rid,
                    f"📝 <b>Заявка в тренеры</b>\n{html.escape(name)}",
                    reply_markup=keyboard,
                )
            except Exception:
                logger.info("Не удалось уведомить о заявке %s", rid, exc_info=True)
    except Exception:
        logger.exception("Ошибка рассылки заявки")


# --------------------------------------------------------------------------- #
# API: клубный просмотр (только чтение) и передача занятий
# --------------------------------------------------------------------------- #

@app.get("/api/coach/club/trainings")
async def api_club_trainings(coach: Annotated[dict, Depends(require_coach)]):
    """Предстоящие занятия других тренеров (только просмотр)."""
    rows = await db.list_other_active_trainings(int(time.time()), coach["telegram_id"])
    participants_by_training = await db.get_participants_for_trainings(
        [r["id"] for r in rows]
    )
    cache: dict[Any, dict[str, Any] | None] = {}
    result = []
    for row in rows:
        creator = row["created_by"]
        if creator not in cache:
            cache[creator] = serialize_coach(await db.get_user(creator) if creator else None)
        item = serialize_training(row, viewer_id=coach["telegram_id"])
        item["coach"] = cache[creator]
        item["pending_count"] = sum(
            1
            for p in participants_by_training.get(row["id"], [])
            if _row_status(p) == "pending"
        )
        result.append(item)
    return {"ok": True, "trainings": result}


@app.post("/api/coach/trainings/{training_id}/transfer")
async def api_transfer_training(
    training_id: int,
    payload: CoachIn,
    coach: Annotated[dict, Depends(require_coach)],
):
    """Передаёт занятие другому тренеру (автор занятия или владелец бота)."""
    try:
        training = await db.get_training(training_id)
        if training is None or training["deleted_at"] or (
            training["created_by"] != coach["telegram_id"] and not coach.get("is_owner")
        ):
            return error_json("Тренировка не найдена", 404)

        target = payload.telegram_id
        if target is None and payload.username:
            found = await db.find_user_by_username(payload.username)
            target = found["telegram_id"] if found is not None else None
        if target is None:
            return error_json("Укажите тренера (telegram_id).", 422)
        if not await db.is_coach_id(target):
            return error_json("Получатель должен быть тренером.", 400)
        if target == training["created_by"]:
            return error_json("Занятие уже принадлежит этому тренеру.", 400)

        await db.set_training_owner(training_id, target)
        _spawn(_notify_training_transferred(target, training))
        return {"ok": True, "telegram_id": target}
    except Exception:
        logger.exception("Ошибка передачи занятия")
        return error_json("Внутренняя ошибка сервера", 500)


# --------------------------------------------------------------------------- #
# Прокси аватарок (без сохранения файлов на диск)
# --------------------------------------------------------------------------- #

def _etag_matches(header: str, etag: str) -> bool:
    """Сравнивает ``If-None-Match`` с текущим ETag (включая ``W/``)."""
    for candidate in header.split(","):
        value = candidate.strip()
        if value in {"*", etag, f"W/{etag}"}:
            return True
    return False


def _avatar_response(
    request: Request,
    content: bytes,
    media_type: str,
    version: str,
    *,
    immutable: bool,
) -> Response:
    """Ответ с ETag/304 и правильным кэшированием версионированного URL."""
    etag = f'"{version}"'
    cache_control = (
        f"private, max-age={AVATAR_URL_TTL_SECONDS}, immutable"
        if immutable
        else "private, no-cache"
    )
    headers = {"Cache-Control": cache_control, "ETag": etag}
    if _etag_matches(request.headers.get("if-none-match", ""), etag):
        return Response(status_code=304, headers=headers)
    headers["Content-Length"] = str(len(content))
    return Response(content, media_type=media_type, headers=headers)


async def _download_avatar(
    telegram_id: int, file_id: str | None
) -> tuple[bytes, str] | None:
    """Скачивает файл из Telegram; ``None`` — фото нет, исключение — сбой."""
    if not file_id:
        return None
    try:
        file = await app.state.bot.get_file(file_id)
        if not file.file_path:
            return None
        buffer = await app.state.bot.download_file(file.file_path)
    except TelegramBadRequest as exc:
        # file_id живёт не вечно и перестаёт работать после смены фото или
        # чистки на стороне Telegram. Это не сбой сервера: вызывающий код
        # обновит file_id и повторит попытку, иначе каждый <img> получал 502
        # и клиенты бесконечно повторяли запрос.
        logger.warning("Telegram не отдал аватарку %s: %s", telegram_id, exc)
        raise _AvatarFileGone from exc
    except Exception as exc:
        logger.warning("Не удалось скачать аватарку %s", telegram_id, exc_info=True)
        raise HTTPException(status_code=502, detail="Telegram недоступен.") from exc

    content = buffer.getvalue()
    if not content:
        return None
    if len(content) > _AVATAR_MAX_BYTES:
        logger.warning(
            "Аватарка %s слишком большая: %d байт", telegram_id, len(content)
        )
        raise HTTPException(status_code=502, detail="Аватарка слишком большая.")
    # Декодирование и ресайз — CPU-работа. На одном uvicorn-воркере она не
    # должна блокировать event loop: первое открытие тянет 10–20 аватарок,
    # и синхронный LANCZOS задерживал бы /api/me на сотни миллисекунд.
    return await asyncio.to_thread(
        shrink_avatar, content, sniff_media_type(content)
    )


async def _refresh_stale_avatar(
    telegram_id: int, old_version: str
) -> tuple[tuple[bytes, str] | None, str]:
    """
    Обновляет устаревший file_id и пытается скачать фото ещё раз.

    Возвращает ``(файл_или_None, новая_версия)``. Если у пользователя больше
    нет фото или Telegram не дал рабочий file_id, обе версии (старая ссылка
    и новая) попадают в negative cache, чтобы клиенты не долбили Telegram
    повторными запросами. Сетевой сбой Telegram не считается удалением фото:
    file_id сохраняется, ответ — 502, следующий запрос попробует снова.
    """
    store = _avatar_store()
    refreshed = await bot_module._cache_avatar(app.state.bot, telegram_id)
    if not refreshed:
        raise HTTPException(status_code=502, detail="Telegram недоступен.")

    # Старая ссылка уже не оживёт: её версия привязана к битому file_id.
    store.mark_missing(telegram_id, old_version)

    row = await db.get_user(telegram_id)
    new_file_id = row["avatar_file_id"] if row is not None else None
    new_version = avatar_version(settings.bot_token, telegram_id, new_file_id)
    try:
        downloaded = await _download_avatar(telegram_id, new_file_id)
    except _AvatarFileGone:
        downloaded = None
    if downloaded is not None:
        return downloaded, new_version

    # Telegram ответил, но рабочего file_id нет (фото нет или он тоже битый).
    await db.clear_user_avatar(telegram_id)
    empty_version = avatar_version(settings.bot_token, telegram_id, None)
    store.mark_missing(telegram_id, new_version)
    store.mark_missing(telegram_id, empty_version)
    return None, empty_version


async def _serve_avatar(
    request: Request,
    telegram_id: int,
    token: str,
    requested_version: str | None,
) -> Response:
    """Общая логика версионированного и старого (без версии) URL."""
    real = (
        verify_scoped_token(settings.bot_token, token, "avatar_real", telegram_id)
        == telegram_id
    )
    if not real and verify_scoped_token(
        settings.bot_token, token, "avatar", telegram_id
    ) != telegram_id:
        raise HTTPException(status_code=401, detail="Требуется авторизация.")

    row = await db.get_user(telegram_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Аватарка недоступна.")
    if not real and row["display_mode"] == "animal":
        # Пользователь выбрал анонимный режим: публичная ссылка больше не
        # должна отдавать его фотографию, даже если старый токен ещё жив.
        raise HTTPException(status_code=404, detail="Аватарка скрыта.")

    file_id = row["avatar_file_id"]
    store = _avatar_store()
    version = avatar_version(settings.bot_token, telegram_id, file_id)
    if not file_id:
        # Пользователь мог запустить бота до появления кэша аватарок.
        # Negative cache не даёт дёргать Telegram на каждый <img>.
        if store.is_missing(telegram_id, version):
            raise HTTPException(status_code=404, detail="Аватарка недоступна.")
        await bot_module._cache_avatar(app.state.bot, telegram_id)
        row = await db.get_user(telegram_id)
        file_id = row["avatar_file_id"] if row is not None else None
        version = avatar_version(settings.bot_token, telegram_id, file_id)

    cached = await store.get(telegram_id, version)

    if cached is None:
        if store.is_missing(telegram_id, version):
            raise HTTPException(status_code=404, detail="Аватарка недоступна.")
        async with store.single_flight(telegram_id, version):
            cached = await store.get(telegram_id, version)
            if cached is None:
                try:
                    downloaded = await _download_avatar(telegram_id, file_id)
                except _AvatarFileGone:
                    downloaded, version = await _refresh_stale_avatar(
                        telegram_id, version
                    )
                if downloaded is None:
                    store.mark_missing(telegram_id, version)
                    raise HTTPException(status_code=404, detail="Аватарка недоступна.")
                cached = downloaded
                await store.put(telegram_id, version, *cached)

    content, media_type = cached
    # Старый URL без версии и URL с устаревшей версией не кэшируем надолго:
    # следующая сериализация уже отдаст актуальный версионированный адрес.
    immutable = requested_version == version
    return _avatar_response(
        request, content, media_type, version, immutable=immutable
    )


@app.get("/api/avatar/{telegram_id}")
async def api_avatar_legacy(telegram_id: int, request: Request, token: str = "") -> Response:
    """Старый URL без версии: работает, но не кэшируется (для открытых страниц)."""
    return await _serve_avatar(request, telegram_id, token, requested_version=None)


@app.get("/api/avatar/{telegram_id}/{version}")
async def api_avatar(
    telegram_id: int, version: str, request: Request, token: str = ""
) -> Response:
    """
    Отдаёт аватарку из кэша или Telegram.

    Авторизация — узким токеном из ``avatar_url``: браузерный <img> не может
    передать заголовок X-Init-Data, а полный initData в URL светить нельзя.
    Версия в пути меняется только при смене фото, поэтому браузер кэширует
    картинку между рендерами и после действий тренера.
    """
    return await _serve_avatar(request, telegram_id, token, requested_version=version)


# --------------------------------------------------------------------------- #
# Вебхук Telegram (используется только при BOT_MODE=webhook)
# --------------------------------------------------------------------------- #

@app.post("/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: Annotated[str, Header()] = "",
):
    # Маршрут существует только для webhook-режима. В polling он не нужен:
    # иначе при пустом/известном секрете можно подделать апдейт от имени владельца.
    if settings.bot_mode != "webhook":
        raise HTTPException(status_code=404, detail="Not Found")
    if not settings.webhook_secret or not hmac.compare_digest(
        x_telegram_bot_api_secret_token.encode("utf-8"),
        settings.webhook_secret.encode("utf-8"),
    ):
        return error_json("Forbidden", 403)
    try:
        payload = await request.json()
        update = Update.model_validate(payload)
        await app.state.dp.feed_webhook_update(app.state.bot, update)
        return {"ok": True}
    except Exception:
        logger.exception("Ошибка обработки вебхука")
        return {"ok": False}
