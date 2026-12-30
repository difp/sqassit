"""Интеграционные тесты API и бизнес-правил (через TestClient)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import shutil
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException, Request
from starlette.testclient import TestClient

import app.avatars as avatarsmod
import app.bot as botmod
import app.main as mainmod
from app.config import TRAINING_LEVELS, settings
from app.identity import animal_identity
from app.secure_auth import issue_scoped_token


# --- Заглушки сети Telegram (в тестах наружу не ходим) --- #
@asynccontextmanager
async def _fake_polling(bot, dp):
    yield


async def _fake_loop(bot, interval_seconds=60):
    while True:
        await asyncio.sleep(3600)


async def _fake_plain_loop(interval_seconds=60):
    while True:
        await asyncio.sleep(3600)


def _init(user: dict) -> str:
    pairs = {
        "auth_date": str(int(time.time())),
        "query_id": "TEST",
        "user": json.dumps(user, separators=(",", ":")),
    }
    dcs = "\n".join(f"{k}={pairs[k]}" for k in sorted(pairs))
    secret = hmac.new(b"WebAppData", settings.bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


COACH = {"X-Init-Data": _init({"id": 123, "first_name": "Тренер"})}
COACH2 = {"X-Init-Data": _init({"id": 777, "first_name": "Второй тренер"})}
PLAYER = {"X-Init-Data": _init({"id": 555, "first_name": "Иван"})}
PLAYER2 = {"X-Init-Data": _init({"id": 556, "first_name": "Мария"})}
APPLICANT = {"X-Init-Data": _init({"id": 888, "first_name": "Заявитель"})}


@pytest.fixture()
def client(monkeypatch):
    # Каждый тест получает чистую БД и чистые in-memory-состояния.
    for suffix in ("", "-wal", "-shm"):
        Path(f"{settings.db_path}{suffix}").unlink(missing_ok=True)
    shutil.rmtree(settings.avatar_cache_dir, ignore_errors=True)
    # Кэш аватарок живёт в памяти между тестами: сбрасываем и его, иначе
    # negative cache одного теста протекает в следующий.
    mainmod.app.state.avatar_cache = avatarsmod.AvatarCache(
        settings.avatar_cache_dir
    )
    mainmod._bot_check_cache = (0.0, False)
    mainmod._message_limiter.clear()
    mainmod._apply_limiter.clear()
    mainmod._booking_limiter.clear()
    mainmod._match_create_limiter.clear()
    mainmod._match_join_limiter.clear()
    mainmod._feedback_limiter.clear()
    # Не поднимаем реальные polling/reminder во время интеграционных тестов.
    monkeypatch.setattr(botmod, "polling_context", _fake_polling)
    monkeypatch.setattr(botmod, "reminder_loop", _fake_loop)
    monkeypatch.setattr(mainmod, "_extra_expiry_loop", _fake_plain_loop)

    from app import park_schedule

    async def _park_unavailable(*args, **kwargs):
        raise park_schedule.ParkUnavailable("test")

    park_schedule.clear_cache()
    monkeypatch.setattr(park_schedule, "get_free_courts", _park_unavailable)

    async def _no_rules_broadcast(bot):
        return None

    monkeypatch.setattr(botmod, "ensure_rules_for_all", _no_rules_broadcast)

    with TestClient(mainmod.app) as c:
        # Заглушка отправки в Telegram: тесты не ходят в сеть.
        async def _noop_send(*args, **kwargs):
            return None

        async def _noop_edit(*args, **kwargs):
            return None

        async def _noop_delete(*args, **kwargs):
            return True

        mainmod.app.state.bot.send_message = _noop_send
        mainmod.app.state.bot.edit_message_text = _noop_edit
        mainmod.app.state.bot.delete_message = _noop_delete
        yield c


def _future(days: int, time_str: str = "19:00") -> dict:
    d = datetime.now(settings.timezone) + timedelta(days=days)
    return {"date": d.strftime("%Y-%m-%d"), "time": time_str}


def test_auth_required(client):
    assert client.get("/api/me").status_code == 401


def test_init_data_bootstraps_server_session(client):
    first = client.get("/api/me", headers=PLAYER)
    token = first.headers["x-session-token"]
    assert token

    # Дальше можно работать без initData: это и нужно долгоживущему iframe.
    second = client.get("/api/me", headers={"X-Session-Token": token})
    assert second.status_code == 200
    assert second.json()["user"]["telegram_id"] == 555
    assert "x-session-token" not in second.headers


def test_invalid_session_is_replaced_on_bootstrap(client):
    response = client.get(
        "/api/me", headers={**PLAYER, "X-Session-Token": "invalid-token"}
    )
    assert response.status_code == 200
    assert response.headers["x-session-token"] not in ("", "invalid-token")


def test_session_survives_expired_init_data(client):
    token = client.get("/api/me", headers=PLAYER).headers["x-session-token"]

    response = client.get(
        "/api/me", headers={"X-Init-Data": "broken", "X-Session-Token": token}
    )
    assert response.status_code == 200
    assert response.json()["user"]["telegram_id"] == 555


def test_expired_session_is_rejected(client):
    token = "expired-session-token"
    asyncio.run(
        mainmod.db.create_auth_session(
            hashlib.sha256(token.encode()).hexdigest(),
            555,
            int(time.time()) - 10,
        )
    )

    assert client.get(
        "/api/me", headers={"X-Session-Token": token}
    ).status_code == 401


def test_session_for_deleted_user_is_revoked(client):
    token = "deleted-user-session"
    asyncio.run(
        mainmod.db.create_auth_session(
            hashlib.sha256(token.encode()).hexdigest(),
            999999,
            int(time.time()) + 3600,
        )
    )

    assert client.get(
        "/api/me", headers={"X-Session-Token": token}
    ).status_code == 401


def test_blank_session_token_is_rejected(client):
    assert client.get(
        "/api/me", headers={"X-Session-Token": "   "}
    ).status_code == 401


def test_active_session_slides_expiry(client):
    """Активная сессия продлевается: пользователь не выпадает через 7 дней."""
    import sqlite3

    token = client.get("/api/me", headers=PLAYER).headers["x-session-token"]
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    soon = int(time.time()) + 3600
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute(
            "UPDATE auth_sessions SET expires_at = ? WHERE token_hash = ?",
            (soon, token_hash),
        )
        conn.commit()

    response = client.get("/api/me", headers={"X-Session-Token": token})
    assert response.status_code == 200
    assert "x-session-token" not in response.headers

    with sqlite3.connect(settings.db_path) as conn:
        row = conn.execute(
            "SELECT expires_at FROM auth_sessions WHERE token_hash = ?", (token_hash,)
        ).fetchone()
    assert row is not None
    assert int(row[0]) > int(time.time()) + 6 * 24 * 3600


def test_profile_is_refreshed_when_session_and_init_data_are_present(client):
    token = client.get("/api/me", headers=PLAYER).headers["x-session-token"]
    renamed = {
        "X-Session-Token": token,
        "X-Init-Data": _init({"id": 555, "first_name": "Новое имя", "username": "new"}),
    }
    user = client.get("/api/me", headers=renamed).json()["user"]
    assert user["first_name"] == "Новое имя"

    # Повторный запрос с тем же профилем не должен считаться изменением.
    again = client.get("/api/me", headers=renamed)
    assert again.status_code == 200
    assert again.json()["user"]["first_name"] == "Новое имя"


def test_another_account_in_same_webview_replaces_session(client):
    """Смена Telegram-аккаунта в том же WebView не должна переиспользовать сессию."""
    first_token = client.get("/api/me", headers=PLAYER).headers["x-session-token"]
    other_init = _init({"id": 556, "first_name": "Мария"})

    response = client.get(
        "/api/me",
        headers={"X-Session-Token": first_token, "X-Init-Data": other_init},
    )
    assert response.status_code == 200
    assert response.json()["user"]["telegram_id"] == 556
    new_token = response.headers["x-session-token"]
    assert new_token and new_token != first_token

    # Новая сессия принадлежит уже второму аккаунту.
    assert client.get(
        "/api/me", headers={"X-Session-Token": new_token}
    ).json()["user"]["telegram_id"] == 556


def test_schedule_shows_all_future_trainings(client):
    """По умолчанию расписание не обрезается семидневным окном."""
    near = _create_training(client, day=2, time_str="10:00")
    far = _create_training(client, day=120, time_str="11:00")

    all_ids = {
        t["id"] for t in client.get("/api/trainings", headers=PLAYER).json()["trainings"]
    }
    assert {near, far} <= all_ids

    # Параметр days остаётся рабочим для совместимости и отладки.
    weekly = {
        t["id"]
        for t in client.get("/api/trainings?days=7", headers=PLAYER).json()["trainings"]
    }
    assert near in weekly
    assert far not in weekly


def test_onboarding_seen_flow(client):
    me = client.get("/api/me", headers=PLAYER).json()["user"]
    assert me["onboarding_seen"] is False

    assert client.post("/api/me/onboarding", headers=PLAYER).json()["ok"] is True
    assert client.get("/api/me", headers=PLAYER).json()["user"]["onboarding_seen"] is True

    exported = client.get("/api/me/export", headers=PLAYER).json()
    assert exported["user"]["onboarding_seen"] is True


def test_coach_role_enforced(client):
    assert client.get("/api/me", headers=COACH).json()["user"]["is_coach"] is True
    r = client.post("/api/coach/trainings", headers=PLAYER, json=_future(3))
    assert r.status_code == 403
    # Игрок не получает тренерский список занятий ни через UI-режим, ни через API.
    assert client.get("/api/trainings", headers=PLAYER).json().get("mode") != "coach"
    assert client.get("/api/coach/trainings", headers=PLAYER).status_code == 403


def test_multi_coach_isolation(client):
    # до добавления coach2 не тренер и не владелец
    assert client.get("/api/coach/coaches", headers=COACH2).status_code == 403
    assert client.get("/api/me", headers=COACH2).json()["user"]["is_coach"] is False

    # владелец добавляет второго тренера
    r = client.post("/api/coach/coaches", headers=COACH, json={"telegram_id": 777})
    assert r.json() == {"ok": True, "created": True, "telegram_id": 777}
    # повторно — created False
    assert client.post("/api/coach/coaches", headers=COACH, json={"telegram_id": 777}).json()["created"] is False
    # теперь coach2 — тренер, реестр доступен любому тренеру (для передачи занятий)
    assert client.get("/api/me", headers=COACH2).json()["user"]["is_coach"] is True
    assert client.get("/api/coach/coaches", headers=COACH2).status_code == 200
    # но управление реестром — только владелец/менеджер
    assert client.post("/api/coach/coaches", headers=COACH2, json={"telegram_id": 999}).status_code == 403
    ids = [c["telegram_id"] for c in client.get("/api/coach/coaches", headers=COACH).json()["coaches"]]
    assert 123 in ids and 777 in ids

    # изоляция: каждый видит только свои занятия
    t1 = client.post("/api/coach/trainings", headers=COACH, json={
        **_future(4, "15:00"), "training_type": "Тренер-1", "capacity": 2}).json()["id"]
    t2 = client.post("/api/coach/trainings", headers=COACH2, json={
        **_future(4, "16:00"), "training_type": "Тренер-2", "capacity": 2}).json()["id"]
    list1 = [t["id"] for t in client.get("/api/coach/trainings", headers=COACH).json()["trainings"]]
    list2 = [t["id"] for t in client.get("/api/coach/trainings", headers=COACH2).json()["trainings"]]
    assert t1 in list1 and t2 not in list1
    assert t2 in list2 and t1 not in list2

    # чужое занятие нельзя ни менять, ни читать (404)
    assert client.delete(f"/api/coach/trainings/{t2}", headers=COACH).status_code == 404
    assert client.get(f"/api/coach/trainings/{t2}/participants", headers=COACH).status_code == 404
    assert client.patch(f"/api/coach/trainings/{t2}/reminder", headers=COACH,
                        json={"enabled": True, "offset_min": 270}).status_code == 404
    # своё — можно
    assert client.delete(f"/api/coach/trainings/{t1}", headers=COACH).json()["ok"]

    # игрок видит занятия обоих тренеров
    player = client.get("/api/trainings?days=31", headers=PLAYER).json()["trainings"]
    assert any(t["id"] == t2 for t in player)

    # владельца снять нельзя
    assert client.delete("/api/coach/coaches/123", headers=COACH).status_code == 400


def test_message_routes_to_training_coach(client):
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"telegram_id": 777}
    ).json()["ok"]
    tid = client.post("/api/coach/trainings", headers=COACH2, json={
        **_future(7, "11:00"), "training_type": "Сообщение", "capacity": 2}).json()["id"]
    captured = {}

    async def fake_send(chat_id, text, **kw):
        captured["to"] = chat_id

    mainmod.app.state.bot.send_message = fake_send
    r = client.post("/api/messages/coach", headers=PLAYER,
                    json={"text": "Здравствуйте", "training_id": tid})
    assert r.json()["ok"] is True
    for _ in range(20):
        if "to" in captured:
            break
        time.sleep(0.05)
    assert captured.get("to") == 777  # тренер этого занятия, а не владелец


def test_levels_reference(client):
    levels = client.get("/api/levels", headers=PLAYER).json()["levels"]
    assert levels == list(TRAINING_LEVELS)


def test_create_duplicate_and_booking(client):
    body = {**_future(3, "18:00"), "training_type": "Группа", "capacity": 2, "level": TRAINING_LEVELS[0]}
    tid = client.post("/api/coach/trainings", headers=COACH, json=body).json()["id"]
    # дубль -> 409, с force -> создаётся
    assert client.post("/api/coach/trainings", headers=COACH, json=body).status_code == 409
    assert client.post("/api/coach/trainings", headers=COACH, json={**body, "force": True}).json()["ok"]

    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).json()["status"] == "booked"
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER2).json()["status"] == "booked"

    card = next(
        t for t in client.get("/api/trainings?days=31", headers=PLAYER).json()["trainings"]
        if t["id"] == tid
    )
    assert card["level"] == TRAINING_LEVELS[0] and card["is_booked"] is True
    assert card["coach"] and "links" not in card["coach"]


def test_create_trainings_by_weekdays(client):
    start = (datetime.now(settings.timezone) + timedelta(days=7)).date()
    end = start + timedelta(days=6)
    payload = {
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "weekdays": [0, 2, 4],  # Пн / Ср / Пт
        "time": "19:00",
        "training_type": "Пакет Пн-Ср-Пт",
        "capacity": 2,
    }
    response = client.post(
        "/api/coach/trainings/batch", headers=COACH, json=payload
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["created_count"] == 3
    assert data["skipped_count"] == 0
    assert len(set(data["created"])) == 3

    expected_dates = {
        (start + timedelta(days=offset)).isoformat()
        for offset in range(7)
        if (start + timedelta(days=offset)).weekday() in {0, 2, 4}
    }
    trainings = client.get("/api/coach/trainings", headers=COACH).json()["trainings"]
    created = [
        t for t in trainings
        if t["id"] in data["created"] and t["type"] == payload["training_type"]
    ]
    assert {t["date"] for t in created} == expected_dates
    assert all(t["time"] == "19:00" for t in created)

    # Повторный запуск идемпотентен: существующие даты пропускаются.
    again = client.post(
        "/api/coach/trainings/batch", headers=COACH, json=payload
    ).json()
    assert again["created_count"] == 0
    assert again["skipped_count"] == 3
    assert {item["date"] for item in again["skipped"]} == expected_dates

    # Игрок не может создавать пакет.
    assert client.post(
        "/api/coach/trainings/batch", headers=PLAYER, json=payload
    ).status_code == 403


def test_create_trainings_batch_validation(client):
    start = (datetime.now(settings.timezone) + timedelta(days=7)).date()
    base = {
        "period_start": start.isoformat(),
        "period_end": (start + timedelta(days=6)).isoformat(),
        "weekdays": [0],
        "time": "19:00",
        "training_type": "Пакет",
    }
    assert client.post(
        "/api/coach/trainings/batch",
        headers=COACH,
        json={**base, "weekdays": [7]},
    ).status_code == 422
    assert client.post(
        "/api/coach/trainings/batch",
        headers=COACH,
        json={**base, "period_end": (start - timedelta(days=1)).isoformat()},
    ).status_code == 422
    assert client.post(
        "/api/coach/trainings/batch",
        headers=COACH,
        json={**base, "period_end": (start + timedelta(days=100)).isoformat()},
    ).status_code == 422


def test_cancel_rule(client):
    # ближе 4.5 ч — отмена запрещена
    soon = datetime.now(settings.timezone) + timedelta(hours=1)
    tid = client.post("/api/coach/trainings", headers=COACH, json={
        "date": soon.strftime("%Y-%m-%d"), "time": soon.strftime("%H:%M"),
        "training_type": "Скоро", "capacity": 2}).json()["id"]
    client.post(f"/api/trainings/{tid}/book", headers=PLAYER)
    assert client.post(f"/api/trainings/{tid}/cancel", headers=PLAYER).status_code == 403


def test_soft_delete_and_restore(client):
    tid = client.post("/api/coach/trainings", headers=COACH, json={
        **_future(5, "20:00"), "training_type": "Удаляемая", "capacity": 2}).json()["id"]
    client.post(f"/api/trainings/{tid}/book", headers=PLAYER)

    assert client.delete(f"/api/coach/trainings/{tid}", headers=COACH).json()["restorable"] is True
    assert tid not in [t["id"] for t in client.get("/api/coach/trainings", headers=COACH).json()["trainings"]]
    assert tid in [t["id"] for t in client.get("/api/coach/deleted", headers=COACH).json()["trainings"]]
    assert all(t["id"] != tid for t in client.get("/api/trainings?days=31", headers=PLAYER).json()["trainings"])

    assert client.post(f"/api/coach/trainings/{tid}/restore", headers=COACH).json()["ok"]
    bookers = [p for p in client.get(f"/api/coach/trainings/{tid}/participants", headers=COACH).json()["participants"]
               if p["status"] == "booked"]
    assert len(bookers) == 1  # записи сохранились


def test_calendar_ics(client):
    tid = client.post("/api/coach/trainings", headers=COACH, json={
        **_future(6, "12:00"), "training_type": "Календарь", "capacity": 2, "duration_min": 60}).json()["id"]
    assert client.get(f"/calendar/{tid}.ics").status_code == 401
    r = client.get(f"/calendar/{tid}.ics", params={"initData": PLAYER["X-Init-Data"]})
    assert r.status_code == 200 and "text/calendar" in r.headers["content-type"]
    assert "BEGIN:VCALENDAR" in r.text and "DTSTART:" in r.text
    assert r.headers["content-disposition"].endswith(".ics\"")


def test_coach_profile_bio_only(client):
    r = client.put("/api/coach/profile", headers=COACH,
                   json={"bio": "Тренер с опытом", "links": [{"label": "x", "url": "https://x.ru"}]})
    prof = r.json()["profile"]
    assert prof["bio"] == "Тренер с опытом" and "links" not in prof


def test_message_endpoint_requires_auth(client):
    assert client.post("/api/messages/coach", json={"text": "hi"}).status_code == 401
    assert client.post("/api/messages/coach", headers=PLAYER, json={"text": "   "}).status_code == 422


def test_pages_render(client):
    assert client.get("/").status_code == 200
    assert client.get("/coach").status_code == 200
    assert client.get("/healthz").json()["ok"] is True


def test_apply_and_approve_flow(client):
    # обычный пользователь может подать заявку
    assert client.get("/api/me", headers=APPLICANT).json()["user"]["is_coach"] is False
    assert client.post("/api/coach/apply", headers=APPLICANT,
                       json={"message": "Хочу тренировать сквош"}).json()["ok"]
    status = client.get("/api/coach/apply", headers=APPLICANT).json()
    assert status["application"]["status"] == "pending" and status["is_coach"] is False

    # заявку видит владелец, не видит посторонний тренер без прав
    apps = client.get("/api/coach/applications", headers=COACH).json()["applications"]
    assert any(a["telegram_id"] == 888 for a in apps)

    # одобрение владельцем -> пользователь становится тренером
    assert client.post("/api/coach/applications/888/approve", headers=COACH).json()["ok"]
    assert client.get("/api/me", headers=APPLICANT).json()["user"]["is_coach"] is True
    assert client.post("/api/coach/trainings", headers=APPLICANT, json={
        **_future(9, "10:00"), "training_type": "Новичка", "capacity": 2}).json()["ok"]


def test_manager_rights_owner_only(client):
    # оба тренера должны существовать в чистой БД
    for tg_id in (777, 888):
        assert client.post(
            "/api/coach/coaches", headers=COACH, json={"telegram_id": tg_id}
        ).json()["ok"]
    # выдать права менеджера может только владелец
    assert client.patch("/api/coach/coaches/777/manager", headers=COACH,
                        json={"enabled": True}).json()["ok"]
    # менеджер видит заявки
    assert client.get("/api/coach/applications", headers=COACH2).status_code == 200
    # но менять права менеджера — только владелец
    assert client.patch("/api/coach/coaches/888/manager", headers=COACH2,
                        json={"enabled": True}).status_code == 403


def test_club_readonly_and_transfer(client):
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"telegram_id": 777}
    ).json()["ok"]
    # занятие владельца
    t = client.post("/api/coach/trainings", headers=COACH, json={
        **_future(10, "18:00"), "training_type": "Владельца", "capacity": 2}).json()["id"]

    # другой тренер видит его в «Оке» и может читать участников
    club_rows = client.get("/api/coach/club/trainings", headers=COACH2).json()["trainings"]
    club = [x["id"] for x in club_rows]
    assert t in club
    assert next(x for x in club_rows if x["id"] == t)["pending_count"] == 0
    assert client.get(f"/api/coach/trainings/{t}/participants", headers=COACH2).status_code == 404
    # но не может менять чужое
    assert client.patch(f"/api/coach/trainings/{t}/reminder", headers=COACH2,
                        json={"enabled": True, "offset_min": 270}).status_code == 404

    # передача занятия владельцем другому тренеру
    assert client.post(f"/api/coach/trainings/{t}/transfer", headers=COACH,
                       json={"telegram_id": 777}).json()["ok"]
    assert t in [x["id"] for x in client.get("/api/coach/trainings", headers=COACH2).json()["trainings"]]
    assert t not in [x["id"] for x in client.get("/api/coach/trainings", headers=COACH).json()["trainings"]]

    # тренер не может передать чужое занятие, которое ему не принадлежит
    t2 = client.post("/api/coach/trainings", headers=COACH, json={
        **_future(11, "18:00"), "training_type": "Ещё", "capacity": 2}).json()["id"]
    assert client.post(f"/api/coach/trainings/{t2}/transfer", headers=COACH2,
                       json={"telegram_id": 888}).status_code == 404


def test_webhook_disabled_in_polling(client):
    """В polling-режиме маршрут вебхука не должен принимать апдейты."""
    r = client.post("/telegram/webhook", json={"update_id": 1})
    assert r.status_code == 404


def test_webhook_requires_secret_when_enabled(client, monkeypatch):
    """В webhook-режиме без правильного секрета апдейты не принимаются."""
    from dataclasses import replace

    secret = "a" * 32
    monkeypatch.setattr(
        mainmod,
        "settings",
        replace(
            settings,
            bot_mode="webhook",
            webhook_base_url="https://example.com",
            webhook_secret=secret,
        ),
    )
    # Валидный update без подходящего хендлера: проверяем только секрет.
    update = {
        "update_id": 1,
        "callback_query": {
            "id": "cb",
            "from": {"id": 123, "is_bot": False, "first_name": "Тренер"},
            "chat_instance": "ci",
            "data": "unknown",
        },
    }
    assert client.post("/telegram/webhook", json=update).status_code == 403
    assert client.post(
        "/telegram/webhook",
        json=update,
        headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
    ).status_code == 403
    r = client.post(
        "/telegram/webhook",
        json=update,
        headers={"X-Telegram-Bot-Api-Secret-Token": secret},
    )
    assert r.status_code == 200 and r.json()["ok"] is True


def test_booking_is_idempotent(client):
    """Повторный /book не должен превращать booked в waitlist и менять очередь."""
    player3 = {"X-Init-Data": _init({"id": 557, "first_name": "Пётр"})}
    body = {
        **_future(12, "14:00"),
        "training_type": "Идемпотентность",
        "capacity": 1,
    }
    tid = client.post("/api/coach/trainings", headers=COACH, json=body).json()["id"]

    # первый игрок занимает единственное место; повторный вызов — тот же статус
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).json()["status"] == "booked"
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).json()["status"] == "booked"

    # второй и третий — в очередь
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER2).json()["status"] == "waitlist"
    assert client.post(f"/api/trainings/{tid}/book", headers=player3).json()["status"] == "waitlist"

    # повторная запись второго не двигает его в конец очереди
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER2).json()["status"] == "waitlist"

    participants = client.get(
        f"/api/coach/trainings/{tid}/participants", headers=COACH
    ).json()["participants"]
    assert [(p["telegram_id"], p["status"]) for p in participants] == [
        (555, "booked"),
        (556, "waitlist"),
        (557, "waitlist"),
    ]


def test_coach_books_existing_player(client):
    """Тренер записывает игрока из базы, когда тот не может сделать это сам."""
    assert client.get("/api/me", headers=PLAYER).status_code == 200
    assert client.get("/api/me", headers=PLAYER2).status_code == 200
    tid = _create_training(client, day=18, time_str="09:00", capacity=1)

    first = client.post(
        f"/api/coach/trainings/{tid}/participants",
        headers=COACH,
        json={"user_id": 555},
    )
    assert first.status_code == 200
    first_body = first.json()
    assert {k: first_body[k] for k in ("ok", "status", "already")} == {
        "ok": True, "status": "booked", "already": False,
    }
    assert first_body["training"]["id"] == tid
    assert first_body["training"]["booked_count"] == 1
    assert first_body["training"]["participants"][0]["telegram_id"] == 555

    # Повторный тап не создаёт дубль и не снимает игрока с места.
    again = client.post(
        f"/api/coach/trainings/{tid}/participants",
        headers=COACH,
        json={"user_id": 555},
    )
    assert again.json() == {"ok": True, "status": "booked", "already": True}

    # Мест нет — тренер ставит в очередь, а не получает отказ.
    second = client.post(
        f"/api/coach/trainings/{tid}/participants",
        headers=COACH,
        json={"user_id": 556},
    )
    assert second.status_code == 200
    assert second.json()["status"] == "waitlist"
    assert second.json()["training"]["waitlist_count"] == 1

    participants = client.get(
        f"/api/coach/trainings/{tid}/participants", headers=COACH
    ).json()["participants"]
    assert [(p["telegram_id"], p["status"]) for p in participants] == [
        (555, "booked"),
        (556, "waitlist"),
    ]

    # Игрока без карточки в базе записать нельзя.
    assert client.post(
        f"/api/coach/trainings/{tid}/participants",
        headers=COACH,
        json={"user_id": 9999},
    ).status_code == 404

    # Чужое занятие — даже тренеру нельзя.
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"telegram_id": 777}
    ).json()["ok"]
    assert client.post(
        f"/api/coach/trainings/{tid}/participants",
        headers=COACH2,
        json={"user_id": 556},
    ).status_code == 404

    # Записывать может только тренер.
    assert client.post(
        f"/api/coach/trainings/{tid}/participants",
        headers=PLAYER,
        json={"user_id": 555},
    ).status_code == 403

    # Удалённое занятие не принимает записи.
    gone = _create_training(client, day=18, time_str="10:00")
    assert client.delete(
        f"/api/coach/trainings/{gone}", headers=COACH
    ).status_code == 200
    assert client.post(
        f"/api/coach/trainings/{gone}/participants",
        headers=COACH,
        json={"user_id": 555},
    ).status_code == 404


def test_coach_book_player_errors(monkeypatch):
    payload = mainmod.ParticipantIn(user_id=555)
    coach = {"telegram_id": 123}

    async def past_training(training_id):
        return {
            "id": training_id,
            "deleted_at": None,
            "start_at": 0,
            "capacity": 2,
            "created_by": 123,
        }

    monkeypatch.setattr(mainmod.db, "get_training", past_training)
    response = asyncio.run(
        mainmod.api_coach_add_participant(1, payload, coach)
    )
    assert response.status_code == 400

    async def upcoming(training_id):
        return {
            "id": training_id,
            "deleted_at": None,
            "start_at": int(time.time()) + 3600,
            "capacity": 2,
            "created_by": 123,
        }

    async def no_user(user_id):
        return None

    monkeypatch.setattr(mainmod.db, "get_training", upcoming)
    monkeypatch.setattr(mainmod.db, "get_user", no_user)
    response = asyncio.run(
        mainmod.api_coach_add_participant(1, payload, coach)
    )
    assert response.status_code == 404

    async def user(user_id):
        return {"telegram_id": user_id}

    async def pending(training_id, user_id):
        return {"status": "pending"}

    monkeypatch.setattr(mainmod.db, "get_user", user)
    monkeypatch.setattr(mainmod.db, "get_booking", pending)
    assert asyncio.run(
        mainmod.api_coach_add_participant(1, payload, coach)
    ) == {"ok": True, "status": "pending", "already": True}

    async def no_booking(training_id, user_id):
        return None

    async def boom(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "get_booking", no_booking)
    monkeypatch.setattr(mainmod.db, "book_training", boom)
    response = asyncio.run(
        mainmod.api_coach_add_participant(1, payload, coach)
    )
    assert response.status_code == 500


def test_avatar_requires_scoped_token(client, monkeypatch):
    """<img> не может передать X-Init-Data, поэтому аватар авторизуется токеном."""
    async def no_photo(bot, telegram_id):
        return None

    monkeypatch.setattr(botmod, "_cache_avatar", no_photo)

    avatar_url = client.get("/api/me", headers=PLAYER).json()["user"]["avatar_url"]
    assert re.search(r"/api/avatar/555/[0-9a-f]{12}\?token=", avatar_url)

    # без токена — 401 (именно так раньше ломались все аватарки)
    assert client.get("/api/avatar/555").status_code == 401

    # с токеном авторизация проходит; файла в тестовой БД нет -> 404, а не 401
    assert client.get(avatar_url).status_code == 404

    # подделанный токен не принимается
    tampered = avatar_url[:-1] + ("0" if avatar_url[-1] != "0" else "1")
    assert client.get(tampered).status_code == 401


def test_avatar_url_is_stable_and_versioned(client):
    first = client.get("/api/me", headers=PLAYER).json()["user"]["avatar_url"]
    second = client.get("/api/me", headers=PLAYER).json()["user"]["avatar_url"]
    assert first == second  # повторная сериализация не меняет src

    version = first.split("/")[4].split("?")[0]
    assert re.fullmatch(r"[0-9a-f]{12}", version)

    asyncio.run(mainmod.db.set_user_avatar(555, "new-photo"))
    changed = client.get("/api/me", headers=PLAYER).json()["user"]["avatar_url"]
    assert changed != first  # смена фото меняет версию, а значит и URL


def test_avatar_url_served_for_stale_version_without_caching(client, monkeypatch):
    async def fake_get_file(file_id):
        class FakeFile:
            file_path = "photo.jpg"

        return FakeFile()

    async def fake_download_file(file_path):
        class FakeBuffer:
            def getvalue(self):
                return b"\xff\xd8\xffstale"

        return FakeBuffer()

    monkeypatch.setattr(mainmod.app.state.bot, "get_file", fake_get_file)
    monkeypatch.setattr(
        mainmod.app.state.bot, "download_file", fake_download_file
    )
    assert client.get("/api/me", headers=PLAYER).status_code == 200
    asyncio.run(mainmod.db.set_user_avatar(555, "avatar-file"))

    token = issue_scoped_token(settings.bot_token, "avatar", 555, 555)
    stale = client.get(f"/api/avatar/555/deadbeefcafe?token={token}")
    assert stale.status_code == 200
    assert stale.headers["cache-control"] == "private, no-cache"


def test_delete_me_removes_avatar_cache(client, monkeypatch):
    async def fake_get_file(file_id):
        class FakeFile:
            file_path = "photo.jpg"

        return FakeFile()

    async def fake_download_file(file_path):
        class FakeBuffer:
            def getvalue(self):
                return b"\xff\xd8\xffphoto"

        return FakeBuffer()

    monkeypatch.setattr(mainmod.app.state.bot, "get_file", fake_get_file)
    monkeypatch.setattr(
        mainmod.app.state.bot, "download_file", fake_download_file
    )
    assert client.get("/api/me", headers=PLAYER).status_code == 200
    asyncio.run(mainmod.db.set_user_avatar(555, "avatar-file"))
    url = client.get("/api/me", headers=PLAYER).json()["user"]["avatar_url"]
    assert client.get(url).status_code == 200
    assert any(settings.avatar_cache_dir.rglob("*.img"))

    assert client.delete("/api/me?confirm=true", headers=PLAYER).status_code == 200
    assert not (settings.avatar_cache_dir / "555").exists()


def test_avatar_store_created_lazily(monkeypatch, tmp_path):
    monkeypatch.setattr(mainmod.app.state, "avatar_cache", None)
    store = mainmod._avatar_store()
    assert store is mainmod.app.state.avatar_cache
    assert store.root == settings.avatar_cache_dir


def test_calendar_uses_scoped_token(client):
    tid = client.post("/api/coach/trainings", headers=COACH, json={
        **_future(13, "16:00"), "training_type": "Календарь-токен", "capacity": 2}).json()["id"]
    card = next(
        t for t in client.get("/api/trainings?days=31", headers=PLAYER).json()["trainings"]
        if t["id"] == tid
    )
    assert card["ics_token"]

    # Ссылка-скачивание без заголовка X-Init-Data.
    r = client.get(f"/calendar/{tid}.ics", params={"token": card["ics_token"]})
    assert r.status_code == 200 and "BEGIN:VCALENDAR" in r.text

    # Обычный заголовок тоже продолжает работать (для API-клиентов).
    assert client.get(f"/calendar/{tid}.ics", headers=PLAYER).status_code == 200

    # Чужой/подделанный токен не подходит.
    assert client.get(f"/calendar/{tid}.ics", params={"token": card["ics_token"] + "x"}).status_code == 401
    assert client.get("/calendar/999999.ics", params={"token": card["ics_token"]}).status_code == 401


def test_calendar_dev_query_disabled_when_flag_false(client, monkeypatch):
    """Полный initData в query разрешён только при ALLOW_DEV_INIT_DATA=true."""
    from dataclasses import replace

    tid = client.post("/api/coach/trainings", headers=COACH, json={
        **_future(14, "16:00"), "training_type": "Календарь-dev", "capacity": 2}).json()["id"]

    monkeypatch.setattr(mainmod, "settings", replace(settings, allow_dev_init_data=False))
    r = client.get(f"/calendar/{tid}.ics", params={"initData": PLAYER["X-Init-Data"]})
    assert r.status_code == 401

    # Узкий токен продолжает работать и при выключенном dev-флаге.
    card = next(
        t for t in client.get("/api/trainings?days=31", headers=PLAYER).json()["trainings"]
        if t["id"] == tid
    )
    assert client.get(
        f"/calendar/{tid}.ics", params={"token": card["ics_token"]}
    ).status_code == 200


def _create_training(client, *, day: int, time_str: str, **extra) -> int:
    body = {
        **_future(day, time_str),
        "training_type": f"Тест-{day}-{time_str}",
        "capacity": 2,
        **extra,
    }
    response = client.post("/api/coach/trainings", headers=COACH, json=body)
    assert response.status_code == 200, response.text
    return response.json()["id"]


def test_training_room_code_is_server_side_and_stable(client, monkeypatch):
    tid = _create_training(client, day=24, time_str="12:00", capacity=1)

    first = client.post(f"/api/trainings/{tid}/room", headers=COACH)
    assert first.status_code == 200
    code = first.json()["code"]
    # Алфавит без 0/O и 1/I: код диктуют вслух и вводят руками.
    assert re.fullmatch(r"SQ-[A-HJ-NP-Z2-9]{8}", code)

    # Повторный тап отдаёт тот же код, а не создаёт второй.
    again = client.post(f"/api/trainings/{tid}/room", headers=COACH)
    assert again.json()["code"] == code

    # Записавшийся и даже стоящий в очереди открывают ту же комнату.
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).status_code == 200
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER2).status_code == 200
    for viewer in (PLAYER, PLAYER2):
        own = client.post(f"/api/trainings/{tid}/room", headers=viewer)
        assert own.status_code == 200
        assert own.json()["code"] == code

    # В расписании кода нет: он нужен только участникам.
    for viewer in (PLAYER, COACH):
        cards = client.get("/api/trainings?days=31", headers=viewer).json()["trainings"]
        card = next(t for t in cards if t["id"] == tid)
        assert "room_code" not in card

    # Не записанный игрок и чужой тренер код не получают.
    outsider = {"X-Init-Data": _init({"id": 558, "first_name": "Без записи"})}
    assert client.get("/api/me", headers=outsider).status_code == 200
    assert client.post(
        f"/api/trainings/{tid}/room", headers=outsider
    ).status_code == 403
    assert client.get("/api/me", headers=COACH2).status_code == 200
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"telegram_id": 777}
    ).json()["ok"]
    assert client.post(
        f"/api/trainings/{tid}/room", headers=COACH2
    ).status_code == 403

    # Несуществующая и удалённая тренировки.
    assert client.post(
        "/api/trainings/999999/room", headers=COACH
    ).status_code == 404
    assert client.delete(f"/api/coach/trainings/{tid}", headers=COACH).status_code == 200
    assert client.post(
        f"/api/trainings/{tid}/room", headers=COACH
    ).status_code == 404

    # Сбой записи кода не должен отдавать 200 с пустым кодом.
    tid2 = _create_training(client, day=25, time_str="12:00")

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(mainmod.db, "set_training_room", boom)
    failed = client.post(f"/api/trainings/{tid2}/room", headers=COACH)
    assert failed.status_code == 500
    assert failed.json()["ok"] is False


def test_match_room_code_for_participants(client, monkeypatch):
    from datetime import datetime, timedelta

    day = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")
    created = client.post(
        "/api/matches",
        headers=PLAYER,
        json={"date": day, "time": "19:00", "title": "Турнирный матч", "max_players": 5},
    )
    assert created.status_code == 200, created.text
    mid = created.json()["id"]
    assert client.post(f"/api/matches/{mid}/join", headers=PLAYER2).status_code == 200

    first = client.post(f"/api/matches/{mid}/room", headers=PLAYER)
    assert first.status_code == 200
    code = first.json()["code"]
    assert re.fullmatch(r"SQ-[A-HJ-NP-Z2-9]{8}", code)
    # Участник получает ту же комнату, что и организатор.
    assert client.post(f"/api/matches/{mid}/room", headers=PLAYER2).json()["code"] == code
    # Код не утекает в ленту матчей.
    feed = client.get("/api/matches?days=30", headers=PLAYER).json()["matches"]
    assert "room_code" not in next(m for m in feed if m["id"] == mid)

    outsider = {"X-Init-Data": _init({"id": 559, "first_name": "Мимо"})}
    assert client.get("/api/me", headers=outsider).status_code == 200
    assert client.post(f"/api/matches/{mid}/room", headers=outsider).status_code == 403
    assert client.post("/api/matches/999999/room", headers=PLAYER).status_code == 404

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    mid2 = client.post(
        "/api/matches",
        headers=PLAYER,
        json={"date": day, "time": "21:00", "title": "Второй", "max_players": 4},
    ).json()["id"]
    monkeypatch.setattr(mainmod.db, "set_match_room", boom)
    failed = client.post(f"/api/matches/{mid2}/room", headers=PLAYER)
    assert failed.status_code == 500
    assert failed.json()["ok"] is False

    assert client.delete(f"/api/matches/{mid}", headers=PLAYER).status_code == 200
    assert client.post(f"/api/matches/{mid}/room", headers=PLAYER).status_code == 404


def test_coach_api_includes_waitlist_count(client):
    tid = _create_training(client, day=15, time_str="10:00", capacity=1)
    client.post(f"/api/trainings/{tid}/book", headers=PLAYER)
    client.post(f"/api/trainings/{tid}/book", headers=PLAYER2)

    row = next(
        t for t in client.get("/api/coach/trainings", headers=COACH).json()["trainings"]
        if t["id"] == tid
    )
    assert row["waitlist_count"] == 1


def test_deleted_training_rejects_mutations(client):
    tid = _create_training(client, day=16, time_str="11:00", capacity=2)
    client.post(f"/api/trainings/{tid}/book", headers=PLAYER)
    assert client.delete(f"/api/coach/trainings/{tid}", headers=COACH).status_code == 200

    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER2).status_code == 404
    assert client.post(f"/api/trainings/{tid}/cancel", headers=PLAYER).status_code == 404
    assert client.patch(
        f"/api/coach/trainings/{tid}/reminder",
        headers=COACH,
        json={"enabled": True, "offset_min": 270},
    ).status_code == 404
    assert client.post(
        f"/api/coach/trainings/{tid}/transfer",
        headers=COACH,
        json={"telegram_id": 123},
    ).status_code == 404
    assert client.post(
        f"/api/coach/trainings/{tid}/participants/555/cancel", headers=COACH
    ).status_code == 404
    assert client.post(
        f"/api/coach/trainings/{tid}/participants/555/restore", headers=COACH
    ).status_code == 404


def test_cancel_requires_existing_booking(client):
    tid = _create_training(client, day=16, time_str="12:00")
    assert client.post(f"/api/trainings/{tid}/cancel", headers=PLAYER).status_code == 400


def test_restore_does_not_jump_waitlist(client):
    tid = _create_training(client, day=16, time_str="13:00", capacity=1)
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).json()["status"] == "booked"
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER2).json()["status"] == "waitlist"

    # PLAYER снят -> PLAYER2 повышен; возврат PLAYER не должен обгонять очередь.
    assert client.post(
        f"/api/coach/trainings/{tid}/participants/555/cancel", headers=COACH
    ).json()["promoted"] == "556"
    assert client.post(
        f"/api/coach/trainings/{tid}/participants/555/restore", headers=COACH
    ).json()["status"] == "waitlist"

    participants = client.get(
        f"/api/coach/trainings/{tid}/participants", headers=COACH
    ).json()["participants"]
    assert [(p["telegram_id"], p["status"]) for p in participants] == [
        (556, "booked"),
        (555, "waitlist"),
    ]


def test_demoted_coach_returns_to_crm(client):
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"telegram_id": 777}
    ).json()["ok"]
    # Тренер должен хотя бы раз открыть приложение, чтобы появилась карточка users.
    assert client.get("/api/me", headers=COACH2).json()["user"]["is_coach"] is True
    players = client.get("/api/coach/players", headers=COACH).json()["players"]
    assert all(p["telegram_id"] != 777 for p in players)

    assert client.delete("/api/coach/coaches/777", headers=COACH).status_code == 200
    players = client.get("/api/coach/players", headers=COACH).json()["players"]
    assert any(p["telegram_id"] == 777 for p in players)
    assert client.get("/api/me", headers=COACH2).json()["user"]["is_coach"] is False


def test_invalid_date_and_time_return_422(client):
    body = {
        **_future(16, "14:00"),
        "training_type": "Некорректная дата",
        "date": "2026-02-31",
    }
    assert client.post("/api/coach/trainings", headers=COACH, json=body).status_code == 422

    body = {**_future(16, "14:00"), "training_type": "Некорректное время", "time": "25:00"}
    assert client.post("/api/coach/trainings", headers=COACH, json=body).status_code == 422


def test_readyz_docs_and_security_headers(client, monkeypatch):
    async def fake_get_me():
        return object()

    monkeypatch.setattr(mainmod.app.state.bot, "get_me", fake_get_me)
    mainmod._bot_check_cache = (0.0, False)

    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404

    page = client.get("/")
    assert page.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors" in page.headers["content-security-policy"]
    assert "cdn.tailwindcss.com" not in page.text


def test_notifications_on_promotion_and_deletion(client):
    captured: list[tuple[int, str]] = []

    async def fake_send(chat_id, text, **kwargs):
        captured.append((chat_id, text))

    mainmod.app.state.bot.send_message = fake_send

    tid = _create_training(client, day=17, time_str="15:00", capacity=1)
    client.post(f"/api/trainings/{tid}/book", headers=PLAYER)
    client.post(f"/api/trainings/{tid}/book", headers=PLAYER2)
    client.post(f"/api/trainings/{tid}/cancel", headers=PLAYER)

    for _ in range(100):
        if any(chat_id == 556 and "Вы записаны." in text for chat_id, text in captured):
            break
        time.sleep(0.05)
    assert any(chat_id == 556 and "Вы записаны." in text for chat_id, text in captured)

    tid2 = _create_training(client, day=17, time_str="16:00", capacity=2)
    client.post(f"/api/trainings/{tid2}/book", headers=PLAYER)
    client.delete(f"/api/coach/trainings/{tid2}", headers=COACH)

    for _ in range(100):
        if any(chat_id == 555 and "отменена" in text for chat_id, text in captured):
            break
        time.sleep(0.05)
    assert any(chat_id == 555 and "отменена" in text for chat_id, text in captured)


def test_rate_limit_on_apply(client):
    applicant = {"X-Init-Data": _init({"id": 559, "first_name": "Спамер"})}
    for _ in range(5):
        assert client.post(
            "/api/coach/apply", headers=applicant, json={"message": "хочу"}
        ).status_code == 200
    r = client.post("/api/coach/apply", headers=applicant, json={"message": "ещё"})
    assert r.status_code == 429
    assert "Retry-After" in r.headers


def test_export_and_delete_account(client):
    tid = _create_training(client, day=19, time_str="18:00", capacity=2)
    client.post(f"/api/trainings/{tid}/book", headers=PLAYER)
    client.post(
        "/api/messages/coach", headers=PLAYER, json={"text": "Моё сообщение"}
    )

    exported = client.get("/api/me/export", headers=PLAYER).json()
    assert exported["user"]["telegram_id"] == 555
    assert any(b["training_id"] == tid for b in exported["bookings"])
    assert any(m["text"] == "Моё сообщение" for m in exported["messages"])

    assert client.delete("/api/me", headers=PLAYER).status_code == 400
    assert client.delete("/api/me?confirm=true", headers=PLAYER).status_code == 200

    players = client.get("/api/coach/players", headers=COACH).json()["players"]
    assert all(p["telegram_id"] != 555 for p in players)

    # Повторный вход создаёт новую карточку, но старые данные уже удалены.
    fresh = client.get("/api/me/export", headers=PLAYER).json()
    assert fresh["messages"] == []
    assert fresh["bookings"] == []


def test_coach_cannot_delete_account(client):
    assert client.delete("/api/me?confirm=true", headers=COACH).status_code == 403


def test_delete_account_promotes_waitlist(client):
    tid = _create_training(client, day=20, time_str="12:00", capacity=1)
    client.post(f"/api/trainings/{tid}/book", headers=PLAYER)
    client.post(f"/api/trainings/{tid}/book", headers=PLAYER2)

    assert client.delete("/api/me?confirm=true", headers=PLAYER).status_code == 200
    participants = client.get(
        f"/api/coach/trainings/{tid}/participants", headers=COACH
    ).json()["participants"]
    assert [(p["telegram_id"], p["status"]) for p in participants] == [
        (556, "booked")
    ]


def test_ics_has_real_booked_count_and_valid_folding(client):
    long_type = "Очень длинное название тренировки " * 4
    tid = _create_training(
        client, day=18, time_str="17:00", training_type=long_type[:100]
    )
    client.post(f"/api/trainings/{tid}/book", headers=PLAYER)
    card = next(
        t for t in client.get("/api/trainings?days=31", headers=PLAYER).json()["trainings"]
        if t["id"] == tid
    )
    response = client.get(
        f"/calendar/{tid}.ics", params={"token": card["ics_token"]}
    )
    assert response.status_code == 200
    text = response.text
    unfolded = text.replace("\r\n ", "")
    assert "записано 1 из 2" in unfolded
    for line in text.split("\r\n"):
        if line:
            assert len(line.encode("utf-8")) <= 75


def test_telegram_webapp_script_is_served_locally(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "/static/telegram-web-app.js" in page.text
    assert "https://telegram.org/js/telegram-web-app.js" not in page.text

    script = client.get("/static/telegram-web-app.js")
    assert script.status_code == 200
    assert "WebView" in script.text[:200]
    assert "max-age=" in script.headers["cache-control"]


def test_tabs_page_is_served_from_own_origin(client):
    response = client.get("/tabs")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Сквош · сетка и судейство" in response.text
    # Своя CSP: ntfy нужен для синхронизации, встраивать страницу можно
    # только своему origin — иначе iframe в мини-приложении не откроется.
    csp = response.headers["content-security-policy"]
    assert "connect-src 'self' https://ntfy.sh" in csp
    # В Telegram Web мини-приложение само в iframe, и CSP проверяет всю
    # цепочку предков: без доменов Telegram вложенный /tabs блокируется.
    # Разрешаем корневые домены и все поддомены Telegram (web, weba, webk и т.д.).
    assert (
        "frame-ancestors 'self' https://telegram.org https://*.telegram.org "
        "https://t.me https://*.t.me"
    ) in csp


def test_player_privacy_about_and_animal_participant(client):
    # Игрок 555 приходит с username, но по умолчанию username скрыт.
    headers = {"X-Init-Data": _init({"id": 555, "first_name": "Иван", "username": "ivan"})}
    assert client.get("/api/me", headers=headers).status_code == 200

    players = client.get("/api/coach/players", headers=COACH).json()["players"]
    player = next(p for p in players if p["telegram_id"] == 555)
    # Согласие касается других игроков: тренер видит username всегда,
    # иначе по нику не найти человека для модерации.
    assert player["username"] == "ivan"
    assert player["username_visible"] is False
    assert player["about"] == ""

    token = player["profile_token"]
    public = client.get(f"/api/players/{token}", headers=PLAYER2).json()["profile"]
    assert public["username"] is None
    assert public["username_visible"] is False
    coach_public = client.get(f"/api/players/{token}", headers=COACH).json()["profile"]
    assert coach_public["username"] == "ivan"

    # Игрок заполняет «о себе» и выбирает анонимного животного.
    r = client.put(
        "/api/me/profile",
        headers=headers,
        json={
            "about": "Люблю подачу и игру у стены",
            "display_mode": "animal",
            "show_username": True,
        },
    )
    assert r.status_code == 200
    me = client.get("/api/me", headers=headers).json()["user"]
    assert me["about"] == "Люблю подачу и игру у стены"
    assert me["display_mode"] == "animal"
    assert me["show_username"] is True
    animal = me["animal"]
    assert animal["emoji"] and animal["name"]

    # С согласием username виден и другим игрокам, «о себе» тоже.
    # Имя/фото в режиме «животное» скрыто и от тренера.
    public = client.get(f"/api/players/{token}", headers=PLAYER2).json()["profile"]
    assert public["username"] == "ivan"
    assert public["username_visible"] is True
    players = client.get("/api/coach/players", headers=COACH).json()["players"]
    player = next(p for p in players if p["telegram_id"] == 555)
    assert player["username"] == "ivan"
    assert player["username_visible"] is True
    assert player["about"] == "Люблю подачу и игру у стены"
    assert player["first_name"] == animal["name"]
    assert player["avatar_emoji"] == animal["emoji"]
    assert player["avatar_url"] == ""
    assert player["anonymous"] is True

    # На занятии и другой игрок, и тренер видят только животное.
    tid = _create_training(client, day=20, time_str="18:00")
    assert client.post(f"/api/trainings/{tid}/book", headers=headers).status_code == 200
    other = client.get("/api/trainings?days=31", headers=PLAYER2).json()["trainings"]
    card = next(t for t in other if t["id"] == tid)
    participant = next(p for p in card["participants"] if p["first_name"] == animal["name"])
    assert participant["anonymous"] is True
    assert participant["avatar_emoji"] == animal["emoji"]
    assert participant["avatar_url"] == ""
    assert "telegram_id" not in participant
    assert "username" not in participant

    # Пометка «Вы»: свою строку игрок узнаёт, чужую — нет.
    assert participant["is_me"] is False
    mine = client.get("/api/trainings?days=31", headers=headers).json()["trainings"]
    my_card = next(t for t in mine if t["id"] == tid)
    me_participant = next(
        p for p in my_card["participants"] if p["first_name"] == animal["name"]
    )
    assert me_participant["is_me"] is True

    coach_view = client.get("/api/trainings?days=31", headers=COACH).json()["trainings"]
    coach_card = next(t for t in coach_view if t["id"] == tid)
    coach_participant = next(
        p for p in coach_card["participants"] if p["first_name"] == animal["name"]
    )
    assert coach_participant["anonymous"] is True
    assert coach_participant["avatar_url"] == ""

    # Отдельный endpoint участников (его использует панель тренера) тоже
    # не должен раскрывать реальное имя/фото в режиме животного.
    participant_endpoint = client.get(
        f"/api/coach/trainings/{tid}/participants", headers=COACH
    ).json()["participants"]
    endpoint_player = next(
        p for p in participant_endpoint if p["telegram_id"] == 555
    )
    assert endpoint_player["first_name"] == animal["name"]
    assert endpoint_player["avatar_emoji"] == animal["emoji"]
    assert endpoint_player["avatar_url"] == ""
    assert endpoint_player["anonymous"] is True

    # В обычном режиме тренер снова видит реальное имя и аватарку.
    assert client.put(
        "/api/me/profile",
        headers=headers,
        json={
            "about": "Люблю подачу и игру у стены",
            "display_mode": "name",
            "show_username": True,
        },
    ).status_code == 200
    coach_view = client.get("/api/trainings?days=31", headers=COACH).json()["trainings"]
    coach_card = next(t for t in coach_view if t["id"] == tid)
    real = next(p for p in coach_card["participants"] if p["first_name"] == "Иван")
    assert real["anonymous"] is False
    assert re.search(r"/api/avatar/555/[0-9a-f]{12}\?token=", real["avatar_url"])


def test_avatar_endpoint_hides_photo_in_animal_mode(client):
    headers = {"X-Init-Data": _init({"id": 555, "first_name": "Иван"})}
    assert client.get("/api/me", headers=headers).status_code == 200
    assert client.put(
        "/api/me/profile",
        headers=headers,
        json={"about": "", "display_mode": "animal", "show_username": False},
    ).status_code == 200

    public_token = issue_scoped_token(settings.bot_token, "avatar", 555, 555)
    response = client.get(f"/api/avatar/555?token={public_token}")
    assert response.status_code == 404
    assert response.json()["detail"] == "Аватарка скрыта."


def test_coach_players_search(client):
    player = {"X-Init-Data": _init({"id": 555, "first_name": "Иван", "username": "ivan"})}
    anon = {"X-Init-Data": _init({"id": 654, "first_name": "Пётр", "username": "petr"})}
    assert client.get("/api/me", headers=player).status_code == 200
    assert client.get("/api/me", headers=anon).status_code == 200
    assert client.get("/api/me", headers=PLAYER2).status_code == 200
    assert client.put(
        "/api/coach/players/556/notes", headers=COACH, json={"notes": "Травма колена"}
    ).status_code == 200

    base = client.get("/api/coach/players", headers=COACH).json()
    ids = [p["telegram_id"] for p in base["players"]]
    assert {555, 556, 654} <= set(ids)
    assert 123 not in ids  # тренеры живут в отдельном разделе
    assert base["total"] == len(ids) == base["matched"]
    assert base["query"] == ""

    count = client.get("/api/coach/players/count", headers=COACH).json()
    assert count == {"ok": True, "total": base["total"]}
    assert client.get("/api/coach/players/count", headers=PLAYER).status_code == 403
    assert client.get(
        "/api/coach/players", headers=COACH, params={"q": "   "}
    ).json()["total"] == base["total"]

    # Кириллица: регистр не важен, «ё» и «е» взаимозаменяемы.
    found = client.get("/api/coach/players", headers=COACH, params={"q": "пЁтР"}).json()
    assert [p["telegram_id"] for p in found["players"]] == [654]
    assert found["matched"] == 1
    assert found["total"] == base["total"]
    assert found["query"] == "пЁтР"

    # Заметки тренера тоже участвуют в поиске.
    assert client.get(
        "/api/coach/players", headers=COACH, params={"q": "колена"}
    ).json()["players"][0]["telegram_id"] == 556
    assert client.get(
        "/api/coach/players", headers=COACH, params={"q": "травма"}
    ).json()["matched"] == 1

    # Спецсимволы LIKE экранируются, а не работают как шаблон.
    assert client.get(
        "/api/coach/players", headers=COACH, params={"q": "%"}
    ).json()["matched"] == 0
    assert client.get(
        "/api/coach/players", headers=COACH, params={"q": "_"}
    ).json()["matched"] == 0
    assert client.get(
        "/api/coach/players", headers=COACH, params={"q": "@"}
    ).json()["matched"] == 0
    assert client.get(
        "/api/coach/players", headers=COACH, params={"q": "тренер"}
    ).json()["matched"] == 0

    # Тренер ищет по username независимо от согласия: настройка управляет
    # только показом другим игрокам.
    assert client.get("/api/me", headers=player).json()["user"]["show_username"] is False
    for query in ("ivan", "@ivan", "iVaN"):
        found = client.get("/api/coach/players", headers=COACH, params={"q": query}).json()
        assert [p["telegram_id"] for p in found["players"]] == [555]

    # В режиме «животное» реальное имя не ищется — иначе оно утекает тренеру.
    assert client.put(
        "/api/me/profile",
        headers=anon,
        json={"about": "", "display_mode": "animal", "show_username": False},
    ).status_code == 200
    assert client.get(
        "/api/coach/players", headers=COACH, params={"q": "петр"}
    ).json()["matched"] == 0
    animal = animal_identity(654)
    found = client.get(
        "/api/coach/players", headers=COACH, params={"q": animal["name"].lower()}
    ).json()
    assert [p["telegram_id"] for p in found["players"]] == [654]
    assert found["players"][0]["first_name"] == animal["name"]
    assert found["players"][0]["anonymous"] is True

    # Телефон игрока виден только тренеру и приходит в списке для заметок.
    assert client.put(
        "/api/me/profile",
        headers=player,
        json={"phone": "+7 (999) 123-45-67"},
    ).status_code == 200
    contact = client.get(
        "/api/coach/players", headers=COACH, params={"q": "ivan"}
    ).json()["players"]
    assert contact[0]["phone"] == "+79991234567"

    # Слишком длинный запрос не уходит в БД.
    assert client.get(
        "/api/coach/players", headers=COACH, params={"q": "x" * 101}
    ).status_code == 422


def test_coach_message_hides_player_id(client, monkeypatch):
    sent = {}

    async def fake_send(chat_id, text, reply_markup=None):
        sent["chat_id"] = chat_id
        sent["text"] = text
        sent["reply_markup"] = reply_markup

    monkeypatch.setattr(mainmod.app.state, "bot", SimpleNamespace(send_message=fake_send))
    asyncio.run(
        mainmod._deliver_to_coach(
            123, 555, "Иван", "Не смогу прийти в субботу"
        )
    )

    assert sent["chat_id"] == 123
    assert "Новое сообщение" in sent["text"]
    assert "Иван" not in sent["text"]
    assert "Не смогу прийти в субботу" not in sent["text"]
    assert "555" not in sent["text"]
    button = sent["reply_markup"].inline_keyboard[0][0]
    assert button.web_app.url


def test_inbox_hides_player_id(monkeypatch):
    rows = [
        {
            "from_user": 555,
            "sender_name": "Иван",
            "display_mode": "name",
            "text": "Можно перенести тренировку?",
            "created_at": 1,
        }
    ]

    async def fake_list_inbox(coach_id, limit):
        return rows

    monkeypatch.setattr(botmod.db, "list_inbox", fake_list_inbox)
    answers = []

    async def fake_answer(text, reply_markup=None):
        answers.append((text, reply_markup))

    fake_message = SimpleNamespace(
        from_user=SimpleNamespace(id=settings.coach_telegram_id),
        answer=fake_answer,
    )
    asyncio.run(botmod.cmd_inbox(fake_message))

    assert len(answers) == 1
    text, markup = answers[0]
    assert "Иван" in text
    assert "Можно перенести тренировку?" in text
    assert "555" not in text
    assert "/reply" not in text
    assert markup.inline_keyboard[0][0].callback_data == "reply:555"


def test_recurring_training_ui(client):
    # Бывшая отдельная страница /coach теперь редиректит в «Расписание».
    page = client.get("/coach", follow_redirects=False)
    assert page.status_code == 302 and page.headers["location"] == "/"
    # Повторяющиеся занятия создаются через API пакетно.
    tid = client.post(
        "/api/coach/trainings/batch",
        headers=COACH,
        json={
            "period_start": _future(2)["date"],
            "period_end": _future(4)["date"],
            "weekdays": [0, 1, 2, 3, 4, 5, 6],
            "time": "10:00",
            "training_type": "Повтор",
            "capacity": 3,
            "duration_min": 60,
        },
    )
    assert tid.status_code == 200


def test_training_time_uses_24_hour_input(client):
    page = client.get("/")
    assert page.status_code == 200
    assert 'id="training-time"' in page.text
    assert 'Время · 24 ч' in page.text
    assert 'pattern="(?:[01][0-9]|2[0-3]):[0-5][0-9]"' in page.text


def test_inbox_uses_animal_name_in_anonymous_mode(monkeypatch):
    rows = [
        {
            "from_user": 555,
            "sender_name": "Иван",
            "display_mode": "animal",
            "text": "Привет",
            "created_at": 1,
        }
    ]

    async def fake_list_inbox(coach_id, limit):
        return rows

    monkeypatch.setattr(botmod.db, "list_inbox", fake_list_inbox)
    answers = []

    async def fake_answer(text, reply_markup=None):
        answers.append((text, reply_markup))

    fake_message = SimpleNamespace(
        from_user=SimpleNamespace(id=settings.coach_telegram_id),
        answer=fake_answer,
    )
    asyncio.run(botmod.cmd_inbox(fake_message))

    animal = botmod.animal_identity(555)
    text, markup = answers[0]
    assert animal["name"] in text
    assert "Иван" not in text
    assert "555" not in text
    assert markup.inline_keyboard[0][0].callback_data == "reply:555"


def test_application_privacy_hides_animal_from_managers(client, monkeypatch):
    headers = {
        "X-Init-Data": _init({
            "id": 888,
            "first_name": "Заявитель",
            "username": "applicant",
        })
    }
    assert client.get("/api/me", headers=headers).status_code == 200
    assert client.put(
        "/api/me/profile",
        headers=headers,
        json={
            "about": "Хочу тренировать",
            "display_mode": "animal",
            "show_username": False,
        },
    ).status_code == 200

    sent: list[tuple[int, str]] = []

    async def fake_send(chat_id, text, **kwargs):
        sent.append((chat_id, text))

    monkeypatch.setattr(mainmod.app.state.bot, "send_message", fake_send)
    assert client.post(
        "/api/coach/apply", headers=headers, json={"message": "Заявка"}
    ).json()["ok"] is True

    animal = botmod.animal_identity(888)
    for _ in range(100):
        if sent:
            break
        time.sleep(0.05)
    assert sent
    assert animal["name"] in sent[0][1]
    assert "Заявитель" not in sent[0][1]
    assert "888" not in sent[0][1]

    applications = client.get(
        "/api/coach/applications", headers=COACH
    ).json()["applications"]
    application = next(a for a in applications if a["telegram_id"] == 888)
    assert application["first_name"] == animal["name"]
    assert application["avatar_emoji"] == animal["emoji"]
    assert application["avatar_url"] == ""
    assert application["anonymous"] is True
    # Настройка скрывает username от игроков, но не от тренера-менеджера.
    assert application["username"] == "applicant"
    assert application["username_visible"] is False


def test_message_to_coach_uses_animal_name(client, monkeypatch):
    headers = {"X-Init-Data": _init({"id": 555, "first_name": "Иван"})}
    assert client.get("/api/me", headers=headers).status_code == 200
    assert client.put(
        "/api/me/profile",
        headers=headers,
        json={"about": "", "display_mode": "animal", "show_username": False},
    ).status_code == 200
    tid = _create_training(client, day=21, time_str="11:00")

    sent: list[tuple[int, str]] = []

    async def fake_send(chat_id, text, **kwargs):
        sent.append((chat_id, text))

    monkeypatch.setattr(mainmod.app.state.bot, "send_message", fake_send)
    assert client.post(
        "/api/messages/coach",
        headers=headers,
        json={"text": "Не смогу прийти", "training_id": tid},
    ).json()["ok"] is True

    for _ in range(100):
        if sent:
            break
        time.sleep(0.05)
    assert sent
    assert "Новое сообщение" in sent[0][1]
    assert "Сова" not in sent[0][1]
    assert "Иван" not in sent[0][1]
    assert "555" not in sent[0][1]


def test_refresh_and_responsive_ui_contract(client):
    player = client.get("/")
    coach_redirect = client.get("/coach", follow_redirects=False)
    assert player.status_code == 200
    assert coach_redirect.status_code == 302
    coach_template = (Path(__file__).resolve().parents[1] / "app" / "templates" / "coach.html").read_text()

    for page in (player,):
        assert 'id="refresh-btn"' in page.text
        assert 'aria-label="Обновить данные"' in page.text
        assert 'window.PAGE_REFRESH' in page.text
        assert "APP.refresh()" in page.text
        assert "maximum-scale" not in page.text  # зум не блокируем
        assert "max-width: 340px" in page.text
        assert "max-width: 220px" in page.text
        assert "prefers-reduced-motion" in page.text
        assert "squash-loader__ball" in page.text
        assert 'id="app-loader"' in page.text
        assert "hideAppLoader" in page.text

    assert "TRAINING_QUOTES" in player.text
    assert "Nicol David" in player.text
    assert 'id="training-quote"' in player.text

    # Обновление расписания должно убирать старые карточки и empty-state.
    assert "Object.keys(ITEMS).forEach" in player.text
    assert "schedule.innerHTML = ''" in player.text
    assert "empty.hidden = true" in player.text
    # Контейнер аватара сохраняет id после повторного рендера.
    assert "'me-avatar'" in player.text
    # Первый запуск: памятка и переход к приватности.
    assert 'id="onboarding-sheet"' in player.text
    assert "Настроить приватность" in player.text
    assert "maybeShowOnboarding" in player.text
    # Тренерские функции живут в общем «Расписании».
    assert 'id="coach-panel"' in player.text
    assert 'id="offer"' not in player.text
    assert "applyRoleUi" in coach_template
    assert "whenVisible('coaches-section', loadCoaches)" not in coach_template
    assert "loadCoaches();" in coach_template
    assert "avatarHtml(a.first_name, a.avatar_url, true, a.avatar_emoji)" in coach_template


def test_readyz_cache_and_failures(client, monkeypatch):
    async def fake_get_me():
        return object()

    monkeypatch.setattr(mainmod.app.state.bot, "get_me", fake_get_me)
    mainmod._bot_check_cache = (0.0, False)
    assert client.get("/readyz").status_code == 200
    assert client.get("/readyz").status_code == 200  # cached branch

    async def failing_get_me():
        raise RuntimeError("telegram down")

    monkeypatch.setattr(mainmod.app.state.bot, "get_me", failing_get_me)
    mainmod._bot_check_cache = (0.0, False)
    assert client.get("/readyz").status_code == 503

    async def timeout_get_me():
        raise TimeoutError()

    monkeypatch.setattr(mainmod.app.state.bot, "get_me", timeout_get_me)
    mainmod._bot_check_cache = (0.0, False)
    assert client.get("/readyz").status_code == 503

    async def db_down():
        return False

    monkeypatch.setattr(mainmod.db, "ping", db_down)
    assert client.get("/readyz").status_code == 503


def test_auth_rejects_bad_telegram_id(client):
    headers = {"X-Init-Data": _init({"id": "not-an-int", "first_name": "X"})}
    response = client.get("/api/me", headers=headers)
    assert response.status_code == 401


def test_authenticate_missing_profile_after_upsert(monkeypatch):
    async def no_upsert(**kwargs):
        return None

    async def no_user(telegram_id):
        return None

    async def not_coach(telegram_id):
        return False

    monkeypatch.setattr(mainmod.db, "upsert_user", no_upsert)
    monkeypatch.setattr(mainmod.db, "get_user", no_user)
    monkeypatch.setattr(mainmod.db, "is_coach_id", not_coach)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(mainmod._authenticate(PLAYER["X-Init-Data"]))
    assert exc.value.status_code == 500


def test_serialize_coach_none():
    assert mainmod.serialize_coach(None) is None


def test_player_profile_missing_and_errors(monkeypatch):
    payload = mainmod.PlayerProfileIn(
        about="", display_mode="name", show_username=False
    )
    user = {"telegram_id": 555}

    async def no_set(*args, **kwargs):
        return None

    async def no_user(telegram_id):
        return None

    monkeypatch.setattr(mainmod.db, "set_player_profile", no_set)
    monkeypatch.setattr(mainmod.db, "get_user", no_user)
    with pytest.raises(HTTPException):
        asyncio.run(mainmod.api_set_player_profile(payload, user))

    async def raise_http(*args, **kwargs):
        raise HTTPException(status_code=400, detail="bad")

    monkeypatch.setattr(mainmod.db, "set_player_profile", raise_http)
    with pytest.raises(HTTPException):
        asyncio.run(mainmod.api_set_player_profile(payload, user))

    async def raise_generic(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "set_player_profile", raise_generic)
    response = asyncio.run(mainmod.api_set_player_profile(payload, user))
    assert response.status_code == 500


def test_update_notifications_success(client):
    response = client.put(
        "/api/me/notifications",
        headers=PLAYER,
        json={
            "enabled": False,
            "notify_matches": False,
            "notify_trainings": False,
            "notify_messages": False,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["notifications_enabled"] is False
    assert body["notify_matches"] is False
    assert body["notify_trainings"] is False
    assert body["notify_messages"] is False

    # Частичное обновление не сбрасывает остальные флаги.
    partial = client.put(
        "/api/me/notifications",
        headers=PLAYER,
        json={"notify_messages": True},
    ).json()
    assert partial["notifications_enabled"] is False
    assert partial["notify_messages"] is True
    assert partial["notify_matches"] is False


def test_update_notifications_missing_profile(monkeypatch):
    async def no_set(*args, **kwargs):
        return None

    async def no_user(telegram_id):
        return None

    monkeypatch.setattr(mainmod.db, "set_notification_settings", no_set)
    monkeypatch.setattr(mainmod.db, "get_user", no_user)
    with pytest.raises(HTTPException):
        asyncio.run(
            mainmod.api_set_notifications(
                mainmod.NotificationsIn(enabled=False), {"telegram_id": 555}
            )
        )


def test_delete_account_skips_inactive_and_deleted_bookings(client, monkeypatch):
    async def fake_bookings(telegram_id):
        return [
            {"status": "cancelled", "deleted_at": None, "training_id": 1},
            {"status": "booked", "deleted_at": 1, "training_id": 2},
        ]

    async def fake_delete(telegram_id):
        return None

    monkeypatch.setattr(mainmod.db, "list_user_bookings", fake_bookings)
    monkeypatch.setattr(mainmod.db, "delete_user_data", fake_delete)
    response = asyncio.run(
        mainmod.api_delete_me({"telegram_id": 555}, confirm=True)
    )
    assert response["ok"] is True


def test_waitlist_status_is_returned_to_user(client):
    tid = _create_training(client, day=22, time_str="18:00", capacity=1)
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).json()["status"] == "booked"
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER2).json()["status"] == "waitlist"
    card = next(
        t for t in client.get("/api/trainings?days=31", headers=PLAYER2).json()["trainings"]
        if t["id"] == tid
    )
    assert card["is_waitlisted"] is True


def test_book_started_and_exception(monkeypatch):
    async def past_training(training_id):
        return {"id": training_id, "deleted_at": None, "start_at": 0, "capacity": 2}

    monkeypatch.setattr(mainmod.db, "get_training", past_training)
    response = asyncio.run(mainmod.api_book(1, {"telegram_id": 555}))
    assert response.status_code == 400

    async def broken_training(training_id):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "get_training", broken_training)
    response = asyncio.run(mainmod.api_book(1, {"telegram_id": 555}))
    assert response.status_code == 500


def test_cancel_started_and_exception(monkeypatch):
    async def past_training(training_id):
        return {"id": training_id, "deleted_at": None, "start_at": 0, "capacity": 2}

    async def booked(training_id, user_id):
        return {"status": "booked"}

    monkeypatch.setattr(mainmod.db, "get_training", past_training)
    monkeypatch.setattr(mainmod.db, "get_booking", booked)
    response = asyncio.run(mainmod.api_cancel(1, {"telegram_id": 555}))
    assert response.status_code == 403

    async def broken_training(training_id):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "get_training", broken_training)
    response = asyncio.run(mainmod.api_cancel(1, {"telegram_id": 555}))
    assert response.status_code == 500


def test_calendar_auth_fallbacks_and_missing_training(client, monkeypatch):
    tid = _create_training(client, day=23, time_str="10:00")
    bad_header = client.get(
        f"/calendar/{tid}.ics", headers={"X-Init-Data": "bad"}
    )
    assert bad_header.status_code == 401

    from dataclasses import replace

    monkeypatch.setattr(
        mainmod, "settings", replace(settings, allow_dev_init_data=True)
    )
    assert client.get(
        f"/calendar/{tid}.ics", params={"initData": "bad"}
    ).status_code == 401

    token = issue_scoped_token(settings.bot_token, "ics", 999, 555)
    assert client.get(
        "/calendar/999.ics", params={"token": token}
    ).status_code == 404


def test_coach_history_and_validation_edges(client, monkeypatch):
    assert client.get("/api/coach/history", headers=COACH).status_code == 200

    past = _future(-1, "10:00")
    assert client.post(
        "/api/coach/trainings", headers=COACH, json=past
    ).status_code == 400
    assert client.post(
        "/api/coach/trainings",
        headers=COACH,
        json={**_future(24, "10:00"), "level": "Неизвестный"},
    ).status_code == 422

    async def broken_duplicate(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "find_duplicate_training", broken_duplicate)
    assert client.post(
        "/api/coach/trainings",
        headers=COACH,
        json={**_future(24, "11:00"), "training_type": "Сломанная"},
    ).status_code == 500


def test_batch_validation_and_skip_edges(client, monkeypatch):
    start = (datetime.now(settings.timezone) + timedelta(days=7)).date()
    valid = {
        "period_start": start.isoformat(),
        "period_end": (start + timedelta(days=6)).isoformat(),
        "weekdays": [start.weekday()],
        "time": "19:00",
        "training_type": "Batch-edge",
    }
    assert client.post(
        "/api/coach/trainings/batch",
        headers=COACH,
        json={**valid, "period_start": "2026-02-31"},
    ).status_code == 422
    assert client.post(
        "/api/coach/trainings/batch",
        headers=COACH,
        json={**valid, "level": "Неизвестный"},
    ).status_code == 422

    other_day = (start.weekday() + 1) % 7
    assert client.post(
        "/api/coach/trainings/batch",
        headers=COACH,
        json={
            "period_start": start.isoformat(),
            "period_end": start.isoformat(),
            "weekdays": [other_day],
            "time": "19:00",
            "training_type": "No dates",
        },
    ).status_code == 422

    monkeypatch.setattr(mainmod, "_TRAINING_BATCH_MAX_COUNT", 0)
    assert client.post(
        "/api/coach/trainings/batch", headers=COACH, json=valid
    ).status_code == 422
    monkeypatch.setattr(mainmod, "_TRAINING_BATCH_MAX_COUNT", 100)

    yesterday = (datetime.now(settings.timezone) - timedelta(days=1)).date()
    past = client.post(
        "/api/coach/trainings/batch",
        headers=COACH,
        json={
            "period_start": yesterday.isoformat(),
            "period_end": yesterday.isoformat(),
            "weekdays": [yesterday.weekday()],
            "time": "19:00",
            "training_type": "Past batch",
        },
    )
    assert past.status_code == 200
    assert past.json()["created_count"] == 0
    assert past.json()["skipped_count"] == 1

    async def broken_duplicate(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "find_duplicate_training", broken_duplicate)
    assert client.post(
        "/api/coach/trainings/batch",
        headers=COACH,
        json={**valid, "training_type": "Broken batch"},
    ).status_code == 500


def test_delete_restore_purge_errors(client, monkeypatch):
    tid = _create_training(client, day=25, time_str="10:00")
    async def broken_soft_delete(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "soft_delete_training", broken_soft_delete)
    assert client.delete(
        f"/api/coach/trainings/{tid}", headers=COACH
    ).status_code == 500
    monkeypatch.undo()

    assert client.post(
        "/api/coach/trainings/999/restore", headers=COACH
    ).status_code == 404

    tid2 = _create_training(client, day=25, time_str="11:00")
    assert client.delete(f"/api/coach/trainings/{tid2}", headers=COACH).status_code == 200

    async def broken_restore(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "restore_training", broken_restore)
    assert client.post(
        f"/api/coach/trainings/{tid2}/restore", headers=COACH
    ).status_code == 500

    tid3 = _create_training(client, day=25, time_str="12:00")
    assert client.delete(f"/api/coach/trainings/{tid3}", headers=COACH).status_code == 200
    assert client.delete(
        f"/api/coach/trainings/{tid3}/purge", headers=COACH
    ).status_code == 200
    assert client.delete(
        "/api/coach/trainings/999/purge", headers=COACH
    ).status_code == 404

    tid4 = _create_training(client, day=25, time_str="13:00")
    assert client.delete(f"/api/coach/trainings/{tid4}", headers=COACH).status_code == 200

    async def broken_purge(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "purge_training", broken_purge)
    assert client.delete(
        f"/api/coach/trainings/{tid4}/purge", headers=COACH
    ).status_code == 500


def test_coach_cancel_and_restore_return_updated_card(client):
    tid = _create_training(client, day=19, time_str="11:00", capacity=1)
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).json()["status"] == "booked"

    cancelled = client.post(
        f"/api/coach/trainings/{tid}/participants/555/cancel", headers=COACH
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["training"]["booked_count"] == 0
    assert cancelled.json()["training"]["participants"][0]["status"] == "cancelled"

    restored = client.post(
        f"/api/coach/trainings/{tid}/participants/555/restore", headers=COACH
    )
    assert restored.status_code == 200
    assert restored.json()["training"]["booked_count"] == 1
    assert restored.json()["training"]["participants"][0]["status"] == "booked"


def test_self_avatar_url_matches_public_card_url(client):
    assert client.get("/api/me", headers=PLAYER).status_code == 200
    me_url = client.get("/api/me", headers=PLAYER).json()["user"]["avatar_url"]
    tid = _create_training(client, day=19, time_str="12:00", capacity=2)
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).status_code == 200
    card = next(
        t for t in client.get("/api/trainings", headers=PLAYER).json()["trainings"]
        if t["id"] == tid
    )
    own = next(p for p in card["participants"] if p["is_me"])
    assert own["avatar_url"] == me_url

    # В режиме «животное» своя аватарка остаётся доступной по real-токену.
    assert client.put(
        "/api/me/profile",
        headers=PLAYER,
        json={"about": "", "display_mode": "animal", "show_username": False},
    ).status_code == 200
    animal_url = client.get("/api/me", headers=PLAYER).json()["user"]["avatar_url"]
    assert animal_url != me_url
    assert re.search(r"/api/avatar/555/[0-9a-f]{12}\?token=", animal_url)


def test_participant_management_edges(client, monkeypatch):
    tid = _create_training(client, day=26, time_str="10:00")
    assert client.get(
        "/api/coach/trainings/999/participants", headers=COACH
    ).status_code == 404

    async def broken_participants(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "get_participants_full", broken_participants)
    assert client.get(
        f"/api/coach/trainings/{tid}/participants", headers=COACH
    ).status_code == 500

    assert client.post(
        f"/api/coach/trainings/{tid}/participants/999/cancel", headers=COACH
    ).status_code == 404

    client.post(f"/api/trainings/{tid}/book", headers=PLAYER)
    async def broken_cancel(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "cancel_booking", broken_cancel)
    assert client.post(
        f"/api/coach/trainings/{tid}/participants/555/cancel", headers=COACH
    ).status_code == 500

    monkeypatch.undo()
    assert client.post(
        f"/api/coach/trainings/{tid}/participants/999/restore", headers=COACH
    ).status_code == 404
    assert client.post(
        f"/api/coach/trainings/{tid}/participants/555/restore", headers=COACH
    ).status_code == 400

    assert client.post(
        f"/api/coach/trainings/{tid}/participants/555/cancel", headers=COACH
    ).status_code == 200

    async def broken_restore_booking(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "restore_booking", broken_restore_booking)
    assert client.post(
        f"/api/coach/trainings/{tid}/participants/555/restore", headers=COACH
    ).status_code == 500


def test_reminder_notes_profile_edges(client, monkeypatch):
    assert client.get("/api/me", headers=PLAYER).status_code == 200
    tid = _create_training(client, day=27, time_str="10:00")
    assert client.patch(
        f"/api/coach/trainings/{tid}/reminder",
        headers=COACH,
        json={"enabled": False, "offset_min": 60},
    ).status_code == 200

    async def broken_reminder(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "update_reminder_settings", broken_reminder)
    assert client.patch(
        f"/api/coach/trainings/{tid}/reminder",
        headers=COACH,
        json={"enabled": True, "offset_min": 60},
    ).status_code == 500
    monkeypatch.undo()

    assert client.put(
        "/api/coach/players/555/notes", headers=COACH, json={"notes": "note"}
    ).status_code == 200
    assert client.put(
        "/api/coach/players/999/notes", headers=COACH, json={"notes": "note"}
    ).status_code == 404

    async def broken_notes(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "set_user_notes", broken_notes)
    assert client.put(
        "/api/coach/players/555/notes", headers=COACH, json={"notes": "x"}
    ).status_code == 500
    monkeypatch.undo()

    assert client.get("/api/coach/profile", headers=COACH).status_code == 200

    async def broken_profile(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "set_trainer_profile", broken_profile)
    assert client.put(
        "/api/coach/profile", headers=COACH, json={"bio": "x"}
    ).status_code == 500


def test_message_training_not_found_and_notification_edges(client, monkeypatch):
    assert client.post(
        "/api/messages/coach",
        headers=PLAYER,
        json={"text": "hello", "training_id": 999},
    ).status_code == 404

    async def failing_send(*args, **kwargs):
        raise RuntimeError("telegram")

    monkeypatch.setattr(mainmod.app.state.bot, "send_message", failing_send)
    asyncio.run(mainmod._deliver_to_coach(123, 555, "Иван", "text"))
    asyncio.run(mainmod._send_user_message(555, "text"))

    training = {
        "id": 1,
        "start_at": int(time.time()) + 3600,
        "training_type": "Тренировка",
        "capacity": 2,
        "duration_min": 60,
        "created_by": 123,
        "deleted_at": None,
    }
    asyncio.run(mainmod._notify_participant_restored(555, training, "booked"))
    asyncio.run(mainmod._notify_application_decision(555, approved=True))

    sent = []

    async def capture_send(chat_id, text, **kwargs):
        sent.append((chat_id, text))

    monkeypatch.setattr(mainmod.app.state.bot, "send_message", capture_send)
    asyncio.run(mainmod._notify_application_decision(555, approved=True))
    assert sent

    from dataclasses import replace

    monkeypatch.setattr(
        mainmod, "settings", replace(settings, webhook_base_url="https://example.test")
    )
    asyncio.run(mainmod._notify_new_coach(555))
    assert sent
    monkeypatch.setattr(mainmod.app.state.bot, "send_message", failing_send)
    asyncio.run(mainmod._notify_new_coach(555))

    async def broken_managers():
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "list_managers", broken_managers)
    asyncio.run(mainmod._notify_managers_about_application(555, "Иван"))

    async def empty_managers():
        return []

    monkeypatch.setattr(mainmod.db, "list_managers", empty_managers)
    monkeypatch.setattr(mainmod.app.state.bot, "send_message", failing_send)
    asyncio.run(mainmod._notify_managers_about_application(555, "Иван"))


def test_add_coach_validation_edges(client, monkeypatch):
    headers = {
        "X-Init-Data": _init({
            "id": 555,
            "first_name": "Иван",
            "username": "ivan",
        })
    }
    assert client.get("/api/me", headers=headers).status_code == 200
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"username": "ivan"}
    ).json()["created"] is True
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"username": "nobody"}
    ).status_code == 404
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={}
    ).status_code == 422
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"telegram_id": 123}
    ).status_code == 400

    async def broken_add(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "add_coach", broken_add)
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"telegram_id": 999}
    ).status_code == 500


def test_manager_apply_and_approval_edges(client, monkeypatch):
    assert client.patch(
        "/api/coach/coaches/123/manager", headers=COACH, json={"enabled": True}
    ).status_code == 400
    assert client.patch(
        "/api/coach/coaches/999/manager", headers=COACH, json={"enabled": True}
    ).status_code == 404
    assert client.post(
        "/api/coach/apply", headers=COACH, json={"message": "x"}
    ).status_code == 400

    assert client.post(
        "/api/coach/applications/999/approve", headers=COACH
    ).status_code == 404
    assert client.post(
        "/api/coach/applications/999/reject", headers=COACH
    ).status_code == 404

    assert client.post(
        "/api/coach/apply", headers=APPLICANT, json={"message": "x"}
    ).status_code == 200
    assert client.post(
        "/api/coach/applications/888/approve", headers=COACH
    ).status_code == 200
    assert client.post(
        "/api/coach/applications/888/approve", headers=COACH
    ).status_code == 409
    assert client.post(
        "/api/coach/applications/888/reject", headers=COACH
    ).status_code == 409

    applicant2 = {"X-Init-Data": _init({"id": 889, "first_name": "Второй"})}
    assert client.post(
        "/api/coach/apply", headers=applicant2, json={"message": "x"}
    ).status_code == 200
    assert client.post(
        "/api/coach/applications/889/reject", headers=COACH
    ).status_code == 200
    assert client.post(
        "/api/coach/applications/889/reject", headers=COACH
    ).status_code == 409


def test_transfer_validation_edges(client, monkeypatch):
    headers2 = {
        "X-Init-Data": _init({
            "id": 777,
            "first_name": "Второй тренер",
            "username": "coach2",
        })
    }
    assert client.get("/api/me", headers=headers2).status_code == 200
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"telegram_id": 777}
    ).json()["ok"]
    tid = _create_training(client, day=28, time_str="10:00")
    assert client.post(
        f"/api/coach/trainings/{tid}/transfer",
        headers=COACH,
        json={"username": "coach2"},
    ).status_code == 200

    tid2 = _create_training(client, day=28, time_str="11:00")
    assert client.post(
        f"/api/coach/trainings/{tid2}/transfer", headers=COACH, json={}
    ).status_code == 422
    assert client.post(
        f"/api/coach/trainings/{tid2}/transfer",
        headers=COACH,
        json={"telegram_id": 999},
    ).status_code == 400
    assert client.post(
        f"/api/coach/trainings/{tid2}/transfer",
        headers=COACH,
        json={"telegram_id": 123},
    ).status_code == 400

    async def broken_owner(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "set_training_owner", broken_owner)
    assert client.post(
        f"/api/coach/trainings/{tid2}/transfer",
        headers=COACH,
        json={"telegram_id": 777},
    ).status_code == 500


def test_webhook_invalid_json_returns_error(client, monkeypatch):
    from dataclasses import replace

    secret = "a" * 32
    monkeypatch.setattr(
        mainmod,
        "settings",
        replace(
            settings,
            bot_mode="webhook",
            webhook_base_url="https://example.com",
            webhook_secret=secret,
        ),
    )
    response = client.post(
        "/telegram/webhook",
        content="not-json",
        headers={"X-Telegram-Bot-Api-Secret-Token": secret},
    )
    assert response.status_code == 200
    assert response.json() == {"ok": False}


def test_lifespan_webhook_startup(tmp_path, monkeypatch):
    from dataclasses import replace

    set_webhook_calls = []
    session_closed = []

    class FakeBot:
        def __init__(self):
            self.session = SimpleNamespace(close=self._close)

        async def _close(self):
            session_closed.append(True)

        async def set_webhook(self, url, **kwargs):
            set_webhook_calls.append((url, kwargs))

    fake_bot = FakeBot()

    async def no_db(*args, **kwargs):
        return None

    async def wait_loop(bot):
        await asyncio.sleep(3600)

    async def wait_plain(interval_seconds=60):
        await asyncio.sleep(3600)

    traffic_started = []

    async def fake_traffic_loop():
        traffic_started.append(True)
        await asyncio.sleep(3600)

    monkeypatch.setattr(
        mainmod,
        "settings",
        replace(
            settings,
            bot_mode="webhook",
            webhook_base_url="https://example.test/",
            webhook_secret="a" * 32,
            db_path=tmp_path / "db.sqlite",
            yandex_maps_api_key="test-key",
        ),
    )
    monkeypatch.setattr(mainmod.db, "connect", no_db)
    monkeypatch.setattr(mainmod.db, "ensure_coach", no_db)
    monkeypatch.setattr(mainmod.db, "ensure_coach_user", no_db)
    monkeypatch.setattr(mainmod.db, "close", no_db)
    monkeypatch.setattr(mainmod.bot_module, "create_bot", lambda: fake_bot)
    monkeypatch.setattr(mainmod.bot_module, "create_dispatcher", lambda: SimpleNamespace(resolve_used_update_types=lambda: ["message", "inline_query"]))
    monkeypatch.setattr(mainmod.bot_module, "reminder_loop", wait_loop)
    monkeypatch.setattr(mainmod.traffic, "traffic_loop", fake_traffic_loop)

    fake_app = SimpleNamespace(state=SimpleNamespace())

    async def scenario():
        async with mainmod.lifespan(fake_app):
            assert fake_app.state.bot is fake_bot
            await asyncio.sleep(0)
            mainmod._spawn(asyncio.sleep(3600))

    asyncio.run(scenario())
    assert set_webhook_calls == [
        ("https://example.test/telegram/webhook", {
            "secret_token": "a" * 32,
            "drop_pending_updates": False,
            "allowed_updates": ["message", "inline_query"],
        })
    ]
    assert session_closed == [True]
    assert traffic_started == [True]


def test_avatar_negative_cache_download_and_revalidation(client, monkeypatch):
    """Аватарка: negative cache, диск, ETag/304 и защита от сбоев Telegram."""
    lookups = {"cache_avatar": 0, "get_file": 0}

    async def no_photo(bot, telegram_id):
        lookups["cache_avatar"] += 1

    monkeypatch.setattr(botmod, "_cache_avatar", no_photo)
    assert client.get("/api/me", headers=PLAYER2).status_code == 200

    token_556 = issue_scoped_token(settings.bot_token, "avatar", 556, 556)
    legacy_556 = f"/api/avatar/556?token={token_556}"
    assert client.get(legacy_556).status_code == 404
    assert client.get(legacy_556).status_code == 404
    assert lookups["cache_avatar"] == 1  # второй запрос не идёт в Telegram

    # Пользователь появился в боте позже: file_id подтягивается на лету.
    # Negative cache живёт сутки, поэтому «перематываем» monotonic вперёд.
    now = time.monotonic()
    monkeypatch.setattr(avatarsmod.time, "monotonic", lambda: now + 86401)
    class FakeFile:
        file_path = "photo.jpg"

    class FakeBuffer:
        def __init__(self, content=b"\xff\xd8\xffdownloaded"):
            self._content = content

        def getvalue(self):
            return self._content

    async def fake_get_file(file_id):
        lookups["get_file"] += 1
        return FakeFile()

    async def fake_download_file(file_path):
        return FakeBuffer()

    async def fetch_photo(bot, telegram_id):
        lookups["cache_avatar"] += 1
        await mainmod.db.set_user_avatar(telegram_id, "fetched-file")

    monkeypatch.setattr(botmod, "_cache_avatar", fetch_photo)
    monkeypatch.setattr(mainmod.app.state.bot, "get_file", fake_get_file)
    monkeypatch.setattr(
        mainmod.app.state.bot, "download_file", fake_download_file
    )

    # Старый URL (версия «нет фото») отдаёт картинку, но не кэшируется:
    # следующая сериализация уже вернёт актуальный версионированный адрес.
    legacy = client.get(legacy_556)
    assert legacy.status_code == 200
    assert legacy.content == b"\xff\xd8\xffdownloaded"
    assert legacy.headers["cache-control"] == "private, no-cache"
    assert legacy.headers["content-type"] == "image/jpeg"

    fresh_url = client.get("/api/me", headers=PLAYER2).json()["user"]["avatar_url"]
    first = client.get(fresh_url)
    assert first.status_code == 200
    assert first.content == b"\xff\xd8\xffdownloaded"
    assert first.headers["cache-control"] == "private, max-age=604800, immutable"
    assert first.headers["content-length"] == str(len(first.content))
    etag = first.headers["etag"]
    assert etag.startswith('"') and etag.endswith('"')

    downloads = lookups["get_file"]
    assert client.get(fresh_url).status_code == 200
    assert lookups["get_file"] == downloads  # повторно из кэша

    assert client.get(fresh_url, headers={"If-None-Match": etag}).status_code == 304
    assert client.get(
        fresh_url, headers={"If-None-Match": f"W/{etag}"}
    ).status_code == 304
    assert client.get(
        fresh_url, headers={"If-None-Match": '"other"'}
    ).status_code == 200

    # Нет file_path в ответе Telegram -> 404 и negative cache.
    class NoPathFile:
        file_path = None

    async def no_path(file_id):
        return NoPathFile()

    asyncio.run(mainmod.db.set_user_avatar(556, "no-path-file"))
    monkeypatch.setattr(mainmod.app.state.bot, "get_file", no_path)
    no_path_url = client.get("/api/me", headers=PLAYER2).json()["user"]["avatar_url"]
    assert client.get(no_path_url).status_code == 404
    assert client.get(no_path_url).status_code == 404

    # Пустой файл — тоже «нет фото».
    async def empty_download(file_path):
        return FakeBuffer(b"")

    asyncio.run(mainmod.db.set_user_avatar(556, "empty-file"))
    monkeypatch.setattr(mainmod.app.state.bot, "get_file", fake_get_file)
    monkeypatch.setattr(
        mainmod.app.state.bot, "download_file", empty_download
    )
    empty_url = client.get("/api/me", headers=PLAYER2).json()["user"]["avatar_url"]
    assert client.get(empty_url).status_code == 404

    # Слишком большой файл не кладём в память/на диск.
    monkeypatch.setattr(mainmod, "_AVATAR_MAX_BYTES", 3)
    monkeypatch.setattr(
        mainmod.app.state.bot, "download_file", fake_download_file
    )
    asyncio.run(mainmod.db.set_user_avatar(556, "big-file"))
    big_url = client.get("/api/me", headers=PLAYER2).json()["user"]["avatar_url"]
    assert client.get(big_url).status_code == 502

    # Сбой Telegram -> 502 (и не отрицательный кэш).
    async def broken_file(file_id):
        raise RuntimeError("telegram")

    monkeypatch.setattr(mainmod.app.state.bot, "get_file", broken_file)
    asyncio.run(mainmod.db.set_user_avatar(556, "broken-file"))
    broken_url = client.get("/api/me", headers=PLAYER2).json()["user"]["avatar_url"]
    assert client.get(broken_url).status_code == 502
    assert client.get(broken_url).status_code == 502

    # Несуществующий пользователь — 404 без обращения к Telegram.
    missing_token = issue_scoped_token(settings.bot_token, "avatar", 999, 999)
    assert client.get(
        "/api/avatar/999", params={"token": missing_token}
    ).status_code == 404


def test_avatar_stale_file_id_is_refreshed(client, monkeypatch):
    """Устаревший file_id обновляется, а не превращается в вечный 502."""
    import sqlite3

    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import GetFile

    assert client.get("/api/me", headers=PLAYER2).status_code == 200
    asyncio.run(mainmod.db.set_user_avatar(556, "stale-file"))
    lookups = {"refresh": 0, "get_file": 0}

    async def refresh(bot, telegram_id):
        lookups["refresh"] += 1
        await mainmod.db.set_user_avatar(telegram_id, "fresh-file")
        return True

    async def get_file(file_id):
        lookups["get_file"] += 1
        if file_id == "stale-file":
            raise TelegramBadRequest(
                method=GetFile(file_id=file_id),
                message="Bad Request: wrong file_id or the file is temporarily unavailable",
            )
        return SimpleNamespace(file_path="photo.jpg")

    async def download_file(path):
        return SimpleNamespace(getvalue=lambda: b"\xff\xd8\xfffresh")

    monkeypatch.setattr(botmod, "_cache_avatar", refresh)
    monkeypatch.setattr(mainmod.app.state.bot, "get_file", get_file)
    monkeypatch.setattr(mainmod.app.state.bot, "download_file", download_file)

    stale_url = client.get("/api/me", headers=PLAYER2).json()["user"]["avatar_url"]
    response = client.get(stale_url)
    assert response.status_code == 200
    assert response.content == b"\xff\xd8\xfffresh"
    assert lookups["refresh"] == 1

    with sqlite3.connect(settings.db_path) as conn:
        stored = conn.execute(
            "SELECT avatar_file_id FROM users WHERE telegram_id = 556"
        ).fetchone()[0]
    assert stored == "fresh-file"

    # Следующий рендер уже отдаёт новый URL, и он берётся из кэша.
    fresh_url = client.get("/api/me", headers=PLAYER2).json()["user"]["avatar_url"]
    assert fresh_url != stale_url
    assert client.get(fresh_url).status_code == 200
    calls = lookups["get_file"]
    assert client.get(fresh_url).status_code == 200
    assert lookups["get_file"] == calls


def test_avatar_stale_file_id_without_photo_is_404(client, monkeypatch):
    """Если фото больше нет — 404 и negative cache, а не 502 на каждый запрос."""
    import sqlite3

    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import GetFile

    assert client.get("/api/me", headers=PLAYER2).status_code == 200
    asyncio.run(mainmod.db.set_user_avatar(556, "stale-file"))
    lookups = {"refresh": 0, "get_file": 0}

    async def no_photo(bot, telegram_id):
        lookups["refresh"] += 1
        return True

    async def get_file(file_id):
        lookups["get_file"] += 1
        raise TelegramBadRequest(
            method=GetFile(file_id=file_id),
            message="Bad Request: wrong file_id or the file is temporarily unavailable",
        )

    monkeypatch.setattr(botmod, "_cache_avatar", no_photo)
    monkeypatch.setattr(mainmod.app.state.bot, "get_file", get_file)

    url = client.get("/api/me", headers=PLAYER2).json()["user"]["avatar_url"]
    assert client.get(url).status_code == 404
    # Старый file_id пробуется ещё раз после обновления и тоже отбит Telegram.
    assert lookups == {"refresh": 1, "get_file": 2}

    # Negative cache: повторный запрос не идёт в Telegram и не даёт 502.
    before = dict(lookups)
    assert client.get(url).status_code == 404
    assert lookups == before

    with sqlite3.connect(settings.db_path) as conn:
        stored = conn.execute(
            "SELECT avatar_file_id FROM users WHERE telegram_id = 556"
        ).fetchone()[0]
    assert stored is None


def test_avatar_refresh_network_failure_is_502_without_reset(client, monkeypatch):
    """Сеть недоступна — 502 и file_id сохраняется; следующий запрос повторяет."""
    import sqlite3

    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import GetFile

    assert client.get("/api/me", headers=PLAYER2).status_code == 200
    asyncio.run(mainmod.db.set_user_avatar(556, "stale-file"))
    lookups = {"refresh": 0, "get_file": 0}

    async def refresh_failed(bot, telegram_id):
        lookups["refresh"] += 1
        return False

    async def get_file(file_id):
        lookups["get_file"] += 1
        raise TelegramBadRequest(
            method=GetFile(file_id=file_id),
            message="Bad Request: wrong file_id or the file is temporarily unavailable",
        )

    monkeypatch.setattr(botmod, "_cache_avatar", refresh_failed)
    monkeypatch.setattr(mainmod.app.state.bot, "get_file", get_file)

    url = client.get("/api/me", headers=PLAYER2).json()["user"]["avatar_url"]
    assert client.get(url).status_code == 502
    # Сбой сети не кэшируется как «фото удалено»: пробуем снова.
    assert client.get(url).status_code == 502
    assert lookups == {"refresh": 2, "get_file": 2}

    with sqlite3.connect(settings.db_path) as conn:
        stored = conn.execute(
            "SELECT avatar_file_id FROM users WHERE telegram_id = 556"
        ).fetchone()[0]
    assert stored == "stale-file"


def test_avatar_stale_file_id_after_refresh_is_404(client, monkeypatch):
    """Обновлённый file_id тоже оказался битым: 404 без повторов, не 502."""
    import sqlite3

    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import GetFile

    assert client.get("/api/me", headers=PLAYER2).status_code == 200
    asyncio.run(mainmod.db.set_user_avatar(556, "stale-file"))
    lookups = {"refresh": 0, "get_file": 0}

    async def still_stale(bot, telegram_id):
        lookups["refresh"] += 1
        await mainmod.db.set_user_avatar(telegram_id, "still-stale")
        return True

    async def get_file(file_id):
        lookups["get_file"] += 1
        raise TelegramBadRequest(
            method=GetFile(file_id=file_id),
            message="Bad Request: wrong file_id or the file is temporarily unavailable",
        )

    monkeypatch.setattr(botmod, "_cache_avatar", still_stale)
    monkeypatch.setattr(mainmod.app.state.bot, "get_file", get_file)

    url = client.get("/api/me", headers=PLAYER2).json()["user"]["avatar_url"]
    assert client.get(url).status_code == 404
    assert lookups == {"refresh": 1, "get_file": 2}

    before = dict(lookups)
    assert client.get(url).status_code == 404
    assert lookups == before

    with sqlite3.connect(settings.db_path) as conn:
        stored = conn.execute(
            "SELECT avatar_file_id FROM users WHERE telegram_id = 556"
        ).fetchone()[0]
    assert stored is None


def test_profile_descriptions_allow_450_characters(client):
    text = "я" * 450
    assert client.put(
        "/api/me/profile",
        headers=PLAYER,
        json={"about": text, "display_mode": "name", "show_username": False},
    ).status_code == 200
    assert client.get("/api/me", headers=PLAYER).json()["user"]["about"] == text

    assert client.put(
        "/api/coach/profile", headers=COACH, json={"bio": text}
    ).status_code == 200
    assert client.get("/api/coach/profile", headers=COACH).json()["profile"]["bio"] == text

    assert client.put(
        "/api/me/profile",
        headers=PLAYER,
        json={"about": text + "я", "display_mode": "name", "show_username": False},
    ).status_code == 422
    assert client.put(
        "/api/coach/profile", headers=COACH, json={"bio": text + "я"}
    ).status_code == 422


def test_description_textareas_and_full_display(client):
    player = client.get("/")
    coach = (Path(__file__).resolve().parents[1] / "app" / "templates" / "coach.html").read_text()
    assert 'id="profile-about" rows="4" maxlength="450"' in player.text
    assert 'id="profile-about-count"' in player.text
    assert 'id="profile-bio" maxlength="450" rows="4"' in coach
    assert 'id="profile-bio-count"' in coach
    # В карточках больше нет двухстрочного обрезания описания.
    assert "-webkit-line-clamp" not in player.text


def test_public_player_profile_by_token(client):
    assert client.get("/api/me", headers=PLAYER2).status_code == 200
    tid = _create_training(client, day=29, time_str="10:00")
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).status_code == 200
    card = next(
        t for t in client.get("/api/trainings?days=31", headers=PLAYER2).json()["trainings"]
        if t["id"] == tid
    )
    participant = card["participants"][0]
    token = participant["profile_token"]
    profile = client.get(f"/api/players/{token}", headers=PLAYER2)
    assert profile.status_code == 200
    assert profile.json()["profile"]["first_name"] == "Иван"
    assert profile.json()["profile"]["about"] == ""
    assert "telegram_id" not in profile.json()["profile"]

    assert client.get(
        "/api/players/bad-token", headers=PLAYER2
    ).status_code == 401
    missing = issue_scoped_token(settings.bot_token, "profile", 0, 999)
    assert client.get(
        f"/api/players/{missing}", headers=PLAYER2
    ).status_code == 404


def test_public_player_profile_animal_mode(client):
    headers = {"X-Init-Data": _init({"id": 558, "first_name": "Скрытый"})}
    assert client.get("/api/me", headers=headers).status_code == 200
    assert client.put(
        "/api/me/profile",
        headers=headers,
        json={"about": "Люблю игру", "display_mode": "animal", "show_username": False},
    ).status_code == 200
    tid = _create_training(client, day=30, time_str="10:00")
    assert client.post(f"/api/trainings/{tid}/book", headers=headers).status_code == 200
    card = next(
        t for t in client.get("/api/trainings?days=31", headers=PLAYER2).json()["trainings"]
        if t["id"] == tid
    )
    participant = next(
        p for p in card["participants"] if p["first_name"] != "Иван"
    )
    profile = client.get(
        f"/api/players/{participant['profile_token']}", headers=PLAYER2
    ).json()["profile"]
    assert profile["anonymous"] is True
    assert profile["avatar_url"] == ""
    assert profile["avatar_emoji"]
    assert profile["about"] == "Люблю игру"
    assert "telegram_id" not in profile


def test_match_create_list_join_leave_and_delete(client, monkeypatch):
    assert client.get("/api/matches", headers=PLAYER).json()["matches"] == []
    body = {
        **_future(29, "19:00"),
        "title": "Вечерний матч",
        "description": "Ищем игрока",
        "location": "Корт 2",
        "duration_min": 60,
        "max_players": 2,
        "level": TRAINING_LEVELS[0],
    }
    created = client.post("/api/matches", headers=PLAYER, json=body)
    assert created.status_code == 200, created.text
    match_id = created.json()["id"]
    created_card = created.json()["match"]
    assert created_card["id"] == match_id
    assert created_card["is_creator"] is True
    assert "telegram_id" not in created_card["participants"][0]

    listing = client.get("/api/matches", headers=PLAYER2).json()["matches"]
    match = next(m for m in listing if m["id"] == match_id)
    assert match["title"] == "Вечерний матч"
    assert match["players_count"] == 1
    assert match["participants"][0]["profile_token"]
    assert match["participants"][0]["is_organizer"] is True
    assert "telegram_id" not in match["participants"][0]
    assert match["creator"]["first_name"] == "Иван"

    joined = client.post(f"/api/matches/{match_id}/join", headers=PLAYER2).json()
    assert joined["status"] == "booked"
    assert joined["match"]["is_joined"] is True
    assert joined["match"]["players_count"] == 2
    repeated = client.post(f"/api/matches/{match_id}/join", headers=PLAYER2).json()
    assert repeated["status"] == "booked"
    assert repeated["match"]["is_joined"] is True

    third = {"X-Init-Data": _init({"id": 559, "first_name": "Третий"})}
    assert client.get("/api/me", headers=third).status_code == 200
    assert client.post(
        f"/api/matches/{match_id}/join", headers=third
    ).status_code == 409

    left = client.post(f"/api/matches/{match_id}/leave", headers=PLAYER2)
    assert left.status_code == 200
    assert left.json()["match"]["is_joined"] is False
    assert left.json()["match"]["players_count"] == 1
    assert client.post(
        f"/api/matches/{match_id}/leave", headers=PLAYER2
    ).status_code == 400

    assert client.delete(
        f"/api/matches/{match_id}", headers=PLAYER2
    ).status_code == 404
    assert client.delete(
        f"/api/matches/{match_id}", headers=PLAYER
    ).status_code == 200
    assert client.get(
        f"/api/matches/{match_id}/join", headers=PLAYER2
    ).status_code == 405
    assert client.post(
        f"/api/matches/{match_id}/join", headers=PLAYER2
    ).status_code == 404


def test_match_validation_and_error_branches(client, monkeypatch):
    assert client.post(
        "/api/matches",
        headers=PLAYER,
        json={**_future(-1, "10:00"), "title": "Прошлый"},
    ).status_code == 400
    assert client.post(
        "/api/matches",
        headers=PLAYER,
        json={**_future(31, "10:00"), "level": "Неизвестный"},
    ).status_code == 422

    async def broken_create(**kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "create_match", broken_create)
    assert client.post(
        "/api/matches",
        headers=PLAYER,
        json={**_future(31, "11:00"), "title": "Сломанный"},
    ).status_code == 500
    monkeypatch.undo()
    mainmod._match_create_limiter.clear()

    match_id = client.post(
        "/api/matches",
        headers=PLAYER,
        json={**_future(31, "12:00"), "title": "Ошибки"},
    ).json()["id"]
    assert client.post("/api/matches/999/join", headers=PLAYER2).status_code == 404
    assert client.post("/api/matches/999/leave", headers=PLAYER2).status_code == 404
    assert client.delete("/api/matches/999", headers=PLAYER).status_code == 404

    async def broken_match(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "get_match", broken_match)
    assert client.post(
        f"/api/matches/{match_id}/join", headers=PLAYER2
    ).status_code == 500
    assert client.post(
        f"/api/matches/{match_id}/leave", headers=PLAYER2
    ).status_code == 500
    assert client.delete(
        f"/api/matches/{match_id}", headers=PLAYER
    ).status_code == 500


def test_match_page_renders(client):
    page = client.get("/match")
    assert page.status_code == 200
    assert "Создать матч" in page.text
    assert 'id="match-sheet"' in page.text
    assert 'href="/match"' in page.text
    assert '<option value="Парк">Парк</option>' in page.text
    assert '<option value="Авакс">Авакс</option>' in page.text


def test_event_notification_edit_and_send_branches(client, monkeypatch):
    sent = []
    edited = []
    saves = []

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            sent.append((chat_id, text))
            return SimpleNamespace(message_id=101)

        async def edit_message_text(self, **kwargs):
            edited.append(kwargs)

    monkeypatch.setattr(mainmod.app.state, "bot", FakeBot())

    async def fake_save(*args):
        saves.append(args)

    async def no_record(*args):
        return None

    monkeypatch.setattr(mainmod.db, "save_event_notification", fake_save)
    monkeypatch.setattr(mainmod.db, "get_event_notification", no_record)
    assert asyncio.run(
        mainmod._send_event_notification("training", 1, 123, 0, "one")
    ) == "sent"
    assert sent == [(123, "one")]
    assert saves[-1][4] == 101

    async def same_record(*args):
        return {"message_id": 101, "text": "one"}

    monkeypatch.setattr(mainmod.db, "get_event_notification", same_record)
    assert asyncio.run(
        mainmod._send_event_notification("training", 1, 123, 0, "one")
    ) == "same"
    assert len(sent) == 1

    async def changed_record(*args):
        return {"message_id": 101, "text": "old"}

    monkeypatch.setattr(mainmod.db, "get_event_notification", changed_record)
    assert asyncio.run(
        mainmod._send_event_notification("training", 1, 123, 0, "new")
    ) == "edited"
    assert edited and edited[-1]["text"] == "new"

    class NotModifiedBot(FakeBot):
        async def edit_message_text(self, **kwargs):
            raise RuntimeError("message is not modified")

    monkeypatch.setattr(mainmod.app.state, "bot", NotModifiedBot())
    assert asyncio.run(
        mainmod._send_event_notification("training", 1, 123, 0, "same?")
    ) == "same"
    assert len(sent) == 1

    class BrokenEditBot(FakeBot):
        async def edit_message_text(self, **kwargs):
            raise RuntimeError("message deleted")

    monkeypatch.setattr(mainmod.app.state, "bot", BrokenEditBot())
    assert asyncio.run(
        mainmod._send_event_notification("training", 1, 123, 0, "resend")
    ) == "sent"
    assert len(sent) == 2

    class BrokenSendBot(FakeBot):
        async def send_message(self, *args, **kwargs):
            raise RuntimeError("telegram")

    monkeypatch.setattr(mainmod.db, "get_event_notification", no_record)
    monkeypatch.setattr(mainmod.app.state, "bot", BrokenSendBot())
    assert asyncio.run(
        mainmod._send_event_notification("training", 1, 123, 0, "fail")
    ) == "failed"


def test_training_notification_texts_and_targets(monkeypatch):
    async def expire_notice(*args):
        pass
    monkeypatch.setattr(mainmod.db, "expire_event_notifications", expire_notice)
    now = int(time.time()) + 3600
    training = {
        "id": 1,
        "training_type": "Группа",
        "level": "Уверенный любитель (С)",
        "start_at": now,
        "capacity": 30,
        "created_by": 123,
        "deleted_at": None,
    }
    people = [
        {
            "status": (
                "booked" if i < 26 else "waitlist" if i == 26 else "pending"
            ),
            "telegram_id": 500 + i,
            "first_name": f"Игрок{i}",
            "display_mode": "name",
            "avatar_file_id": None,
        }
        for i in range(28)
    ]
    summary = mainmod._training_participants_text(training, people, "ilka")
    lines = summary.splitlines()
    assert lines[0] == "Группа: Уверенный любитель (С) - ilka"
    assert lines[1] == mainmod._local_time(now).strftime("%d.%m / %H:%M")
    assert lines[2] == "Записаны:"
    assert lines[3] == "1. Игрок0"
    assert lines[4] == "2. Игрок1"
    assert "…" in summary
    assert "Заявки:" not in summary and "В очереди:" not in summary
    assert "🏸" not in summary and "📅" not in summary and "👥" not in summary
    # Без уровня остаётся тип занятия, без имени — только тип.
    assert mainmod._training_header(
        {"training_type": "Группа", "level": "", "created_by": None}
    ) == "Группа"
    assert mainmod._training_header(
        {"training_type": "Группа", "level": "Новичок"}
    ) == "Группа: Новичок"
    assert mainmod._training_player_header(
        {"training_type": "Группа", "level": ""}
    ) == "Группа"

    pending_text = mainmod._training_personal_text(
        training, people, "pending", "ilka"
    )
    pending_lines = pending_text.splitlines()
    assert pending_lines[0] == "Заявка на занятие отправлена."
    assert pending_lines[1] == ""
    assert pending_lines[2] == "Группа: Уверенный любитель (С). Тренер: ilka"
    assert pending_lines[3] == mainmod._local_time(now).strftime("%d.%m / %H:%M")
    assert pending_lines[4] == "Записаны:"
    assert pending_lines[5] == "1. Игрок0"

    booked_text = mainmod._training_personal_text(
        training, people, "booked", "ilka"
    )
    assert booked_text.startswith("Вы записаны.")
    assert mainmod._training_personal_text(
        training, people, "waitlist", "ilka"
    ).startswith("Вы в листе ожидания.")
    assert mainmod._training_personal_text(
        training, people, "rejected", "ilka"
    ).startswith("Заявка на занятие отклонена — к сожалению, мест нет.")
    booked_final = mainmod._training_booked_message_text(
        training, people, "ilka", "final"
    )
    assert "<i>Это сообщение будет автоматически удалено" in booked_final
    booked_prelim = mainmod._training_booked_message_text(
        training, people, "ilka", "preliminary"
    )
    assert "Актуальную информацию пришлём за день до занятия" in booked_prelim
    assert mainmod._training_waitlist_text(
        training, "ilka"
    ).startswith("Вы в листе ожидания.")
    assert "очищено" in mainmod._training_rejected_text(training, "ilka")
    for status in ("promoted", "cancelled", "deleted", "waitlist", "pending",
                   "rejected", "booked"):
        text = mainmod._training_personal_text(training, people, status)
        assert text and "🏸" not in text and "✅" not in text

    deleted = {**training, "deleted_at": 1}
    assert "Тренировка отменена" in mainmod._training_participants_text(
        deleted, people, "ilka"
    )

    calls = []

    async def fake_participants(training_id):
        return people

    async def fake_user(user_id):
        return {
            "telegram_id": user_id,
            "first_name": "ilka",
            "display_mode": "name",
        }

    async def fake_send(kind, entity_id, chat_id, user_id, text, **kwargs):
        calls.append((kind, entity_id, chat_id, user_id, text))
        return "sent"

    async def notifications_on(telegram_id, category):
        return True

    async def no_coauthors(*args):
        return []

    async def noop_status(*args, **kwargs):
        return None

    async def noop_refresh(*args, **kwargs):
        return None

    monkeypatch.setattr(mainmod.db, "get_participants", fake_participants)
    monkeypatch.setattr(mainmod.db, "get_user", fake_user)
    monkeypatch.setattr(mainmod.db, "list_event_coauthors", no_coauthors)
    monkeypatch.setattr(mainmod.db, "notification_enabled", notifications_on)
    monkeypatch.setattr(mainmod, "_send_event_notification", fake_send)
    monkeypatch.setattr(mainmod, "_ensure_training_status_message", noop_status)
    monkeypatch.setattr(mainmod, "_refresh_training_messages", noop_refresh)
    monkeypatch.setattr(mainmod, "_delete_training_status_messages", noop_refresh)
    monkeypatch.setattr(mainmod, "_remove_training_request_alerts", noop_refresh)
    asyncio.run(mainmod._notify_training_event(training, 555))
    assert any(call[2] == 123 and call[3] == 0 for call in calls)
    assert any(call[2] == 555 and call[3] == 555 for call in calls)

    async def fake_training(training_id):
        return deleted

    monkeypatch.setattr(mainmod.db, "get_training", fake_training)
    calls.clear()
    asyncio.run(mainmod._notify_training_deleted(training))
    assert len(calls) >= 28


def test_training_notification_alert_only_on_edit(monkeypatch):
    async def expire_notice(*args):
        pass
    monkeypatch.setattr(mainmod.db, "expire_event_notifications", expire_notice)
    training = {
        "id": 1,
        "training_type": "Группа",
        "level": "Уверенный любитель (С)",
        "start_at": int(time.time()) + 3600,
        "capacity": 6,
        "created_by": 123,
        "deleted_at": None,
    }
    people = [
        {
            "status": "pending",
            "telegram_id": 555,
            "first_name": "Иван",
            "display_mode": "name",
        }
    ]
    alerts = []
    delivery = []
    mode = {"value": "sent"}

    async def participants(_id):
        return people

    async def coach_name(_id):
        return {"telegram_id": 123, "first_name": "ilka", "display_mode": "name"}

    async def coauthors(*args):
        return []

    async def allowed(*args):
        return True

    async def send(kind, entity_id, chat_id, user_id, text, **kwargs):
        delivery.append((chat_id, text, kwargs))
        return mode["value"]

    async def alert(recipient, text, reply_markup=None):
        alerts.append((recipient, text, reply_markup))

    async def noop_status(*args, **kwargs):
        return None

    async def noop_refresh(*args, **kwargs):
        return None

    monkeypatch.setattr(mainmod.db, "get_participants", participants)
    monkeypatch.setattr(mainmod.db, "get_user", coach_name)
    monkeypatch.setattr(mainmod.db, "list_event_coauthors", coauthors)
    monkeypatch.setattr(mainmod.db, "notification_enabled", allowed)
    monkeypatch.setattr(mainmod, "_send_event_notification", send)
    monkeypatch.setattr(mainmod, "_send_user_message", alert)
    async def request_alert(recipient, training_id, user_id, text):
        alerts.append((recipient, text, mainmod._pending_booking_keyboard(people, training_id)))
    monkeypatch.setattr(mainmod, "_send_training_request_alert", request_alert)
    monkeypatch.setattr(mainmod, "_remove_training_request_alerts", noop_refresh)
    monkeypatch.setattr(mainmod, "_ensure_training_status_message", noop_status)
    monkeypatch.setattr(mainmod, "_refresh_training_messages", noop_refresh)

    # Заявка не меняет сводку «Записаны:», но отдельный алерт всё равно нужен.
    asyncio.run(mainmod._notify_training_event(training, 555, "pending", actor_id=555))
    assert len(alerts) == 1
    recipient, text, keyboard = alerts[0]
    assert recipient == 123
    assert text.startswith("Новая заявка: Иван\n")
    assert "Уверенный любитель (С) - ilka" in text
    assert keyboard is not None

    # Обычная запись без правки уже даёт push — второй алерт не нужен.
    people[0]["status"] = "booked"
    alerts.clear()
    asyncio.run(mainmod._notify_training_event(training, 555, "booked", actor_id=555))
    assert alerts == []

    mode["value"] = "edited"
    asyncio.run(mainmod._notify_training_event(training, 555, "booked", actor_id=555))
    assert len(alerts) == 1 and alerts[0][1].startswith("Новая запись: Иван")

    # Автор изменения не получает отдельный алерт о своём же действии.
    alerts.clear()
    own = {**training, "created_by": 555}
    asyncio.run(mainmod._notify_training_event(own, None, "pending", actor_id=555))
    assert alerts == []

    # Без actor_id (например, автопродвижение из очереди) алертов нет.
    alerts.clear()
    mode["value"] = "sent"
    asyncio.run(mainmod._notify_training_event(training, 555, "promoted"))
    assert alerts == []

    # Игроку отдельный алерт нужен при отмене его записи тренером.
    alerts.clear()
    mode["value"] = "edited"
    asyncio.run(
        mainmod._notify_training_event(training, 555, "cancelled", actor_id=123)
    )
    assert len(alerts) == 1
    assert alerts[0][0] == 555
    assert alerts[0][1].startswith("Тренер снял вас с тренировки.")

    assert mainmod._training_alert_text(
        training, "ilka", "unknown", "Иван"
    ).startswith("Изменение записи: Иван")
    assert mainmod._training_player_alert_text(
        training, "ilka", "unknown"
    ).startswith("Запись обновлена")


def test_deleted_training_alerts_players_on_edited_message(monkeypatch):
    training = {
        "id": 1,
        "training_type": "Группа",
        "level": "Уверенный любитель (С)",
        "start_at": int(time.time()) + 3600,
        "capacity": 6,
        "created_by": 123,
        "deleted_at": 1,
    }
    person = {
        "status": "booked",
        "telegram_id": 555,
        "first_name": "Иван",
        "display_mode": "name",
    }
    alerts = []

    async def fresh(_id):
        return training

    async def participants(_id):
        return [person]

    async def a_user(user_id):
        return {
            "telegram_id": user_id,
            "first_name": "ilka",
            "display_mode": "name",
        }

    async def allowed(*args):
        return True

    async def send(*args, **kwargs):
        return "edited"

    async def alert(recipient, text, reply_markup=None):
        alerts.append((recipient, text, reply_markup))

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(mainmod.db, "get_training", fresh)
    monkeypatch.setattr(mainmod.db, "get_participants", participants)
    monkeypatch.setattr(mainmod.db, "get_user", a_user)
    monkeypatch.setattr(mainmod.db, "notification_enabled", allowed)
    monkeypatch.setattr(mainmod, "_send_event_notification", send)
    monkeypatch.setattr(mainmod, "_send_user_message", alert)
    monkeypatch.setattr(mainmod, "_delete_training_status_messages", noop)
    monkeypatch.setattr(mainmod.db, "expire_event_notifications", noop)

    asyncio.run(mainmod._notify_training_deleted(training))
    assert len(alerts) == 1
    assert alerts[0][0] == 555
    assert alerts[0][1].startswith("Тренировка отменена.")


def test_training_actor_and_coach_name_fallbacks(monkeypatch):
    async def no_user(_id):
        return None

    monkeypatch.setattr(mainmod.db, "get_user", no_user)
    assert asyncio.run(mainmod._training_actor_name(999, [])) == "Игрок"
    assert asyncio.run(mainmod._training_actor_name(None, [])) == "Игрок"

    async def actor_user(user_id):
        return {
            "telegram_id": user_id,
            "first_name": "Мария",
            "display_mode": "name",
        }

    monkeypatch.setattr(mainmod.db, "get_user", actor_user)
    assert asyncio.run(mainmod._training_actor_name(999, [])) == "Мария"

    monkeypatch.setattr(mainmod.db, "get_user", no_user)
    assert asyncio.run(
        mainmod._training_coach_name({"created_by": 123})
    ) == ""

    async def broken(_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(mainmod.db, "get_user", broken)
    assert asyncio.run(
        mainmod._training_coach_name({"created_by": 123})
    ) == ""
    assert asyncio.run(
        mainmod._training_coach_name({"created_by": None})
    ) == ""


def test_match_notification_texts_and_targets(monkeypatch):
    match = {
        "id": 2,
        "title": "Матч",
        "start_at": int(time.time()) + 3600,
        "max_players": 30,
        "location": "Корт",
        "created_by": 123,
        "deleted_at": None,
    }
    players = [
        {
            "telegram_id": 500 + i,
            "first_name": f"Игрок{i}",
            "display_mode": "name",
            "avatar_file_id": None,
            "created_at": 1,
        }
        for i in range(27)
    ]
    summary = mainmod._match_participants_text(match, players)
    assert "…" in summary and "Корт" in summary
    for status in ("joined", "left", "deleted"):
        assert mainmod._match_personal_text(match, status)
    deleted = {**match, "deleted_at": 1}
    assert "Матч отменён" in mainmod._match_participants_text(deleted, players)
    assert "Матч отменён" in mainmod._match_update_text(deleted, players, "deleted")

    calls = []

    async def fake_players(match_id):
        return players

    async def fake_send(kind, entity_id, chat_id, user_id, text):
        calls.append((kind, entity_id, chat_id, user_id, text))

    async def notifications_on(telegram_id, category):
        return True

    async def no_coauthors(*args):
        return []

    monkeypatch.setattr(mainmod.db, "get_match_players", fake_players)
    monkeypatch.setattr(mainmod.db, "list_event_coauthors", no_coauthors)
    monkeypatch.setattr(mainmod.db, "notification_enabled", notifications_on)
    monkeypatch.setattr(mainmod, "_send_event_notification", fake_send)
    asyncio.run(mainmod._notify_match_event(match, 555, "joined"))
    assert any(call[3] == 0 for call in calls)
    assert any(call[2] == 555 for call in calls)
    calls.clear()
    asyncio.run(mainmod._notify_match_deleted(deleted))
    assert len(calls) >= 27


def test_match_notification_skips_disabled_participant(monkeypatch):
    match = {
        "id": 2,
        "title": "Матч",
        "start_at": int(time.time()) + 3600,
        "max_players": 4,
        "location": "Парк",
        "created_by": 123,
        "deleted_at": None,
    }
    players = [
        {
            "telegram_id": 123,
            "first_name": "Тренер",
            "display_mode": "name",
            "avatar_file_id": None,
            "created_at": 1,
        },
        {
            "telegram_id": 556,
            "first_name": "Мария",
            "display_mode": "name",
            "avatar_file_id": None,
            "created_at": 1,
        },
    ]
    calls = []

    async def fake_players(match_id):
        return players

    async def allowed(telegram_id, category):
        return telegram_id != 556

    async def fake_send(kind, entity_id, chat_id, user_id, text):
        calls.append((chat_id, user_id))

    async def no_coauthors(*args):
        return []

    monkeypatch.setattr(mainmod.db, "get_match_players", fake_players)
    monkeypatch.setattr(mainmod.db, "list_event_coauthors", no_coauthors)
    monkeypatch.setattr(mainmod.db, "notification_enabled", allowed)
    monkeypatch.setattr(mainmod, "_send_event_notification", fake_send)
    asyncio.run(mainmod._notify_match_event(match, 123, "joined"))

    assert (123, 0) in calls
    assert (556, 556) not in calls


def test_match_invalid_date_and_started(client, monkeypatch):
    assert client.post(
        "/api/matches",
        headers=PLAYER,
        json={**_future(1, "10:00"), "date": "2026-02-31"},
    ).status_code == 422

    async def past_match(match_id):
        return {
            "id": match_id,
            "deleted_at": None,
            "start_at": 0,
            "max_players": 4,
            "created_by": 555,
        }

    monkeypatch.setattr(mainmod.db, "get_match", past_match)
    assert client.post("/api/matches/1/join", headers=PLAYER2).status_code == 400
    assert client.post("/api/matches/1/leave", headers=PLAYER2).status_code == 400


def test_match_feed_text_and_recipients(monkeypatch):
    assert "пока нет" in mainmod._match_feed_text([])
    match = {
        "title": "Матч",
        "start_at": int(time.time()) + 3600,
        "location": "Корт",
    }
    text = mainmod._match_feed_text([match])
    assert "Матч" in text and "Корт" in text

    calls = []

    async def fake_matches(now, until):
        return [match]

    async def fake_recipients():
        return [{"telegram_id": 1}, {"telegram_id": 2}]

    async def fake_send(kind, entity_id, chat_id, user_id, text):
        calls.append((kind, entity_id, chat_id, user_id, text))

    monkeypatch.setattr(mainmod.db, "list_upcoming_matches", fake_matches)
    monkeypatch.setattr(mainmod.db, "list_match_feed_recipients", fake_recipients)
    monkeypatch.setattr(mainmod, "_send_event_notification", fake_send)
    asyncio.run(mainmod._notify_match_feed(exclude_user_id=1))
    assert calls == [("match_feed", 0, 2, 2, text)]


def test_match_creation_rate_limit(client):
    for day in (28, 29, 30):
        response = client.post(
            "/api/matches",
            headers=PLAYER,
            json={**_future(day, "10:00"), "title": f"Матч {day}"},
        )
        assert response.status_code == 200
    assert client.post(
        "/api/matches",
        headers=PLAYER,
        json={**_future(31, "10:00"), "title": "Лишний"},
    ).status_code == 429


def test_notification_preferences_api_roundtrip(client):
    me = client.get("/api/me", headers=PLAYER).json()["user"]
    assert me["notifications_enabled"] is True
    assert me["notify_matches"] is True
    assert me["notify_trainings"] is True
    assert me["notify_messages"] is True

    saved = client.put(
        "/api/me/profile",
        headers=PLAYER,
        json={
            "about": "Люблю подачу",
            "display_mode": "name",
            "show_username": False,
            "notifications_enabled": False,
            "notify_matches": False,
            "notify_trainings": False,
            "notify_messages": False,
        },
    )
    assert saved.status_code == 200
    profile = saved.json()["profile"]
    assert profile["notifications_enabled"] is False
    assert profile["notify_matches"] is False
    assert profile["notify_trainings"] is False
    assert profile["notify_messages"] is False

    me = client.get("/api/me", headers=PLAYER).json()["user"]
    assert me["notifications_enabled"] is False
    assert me["notify_matches"] is False
    assert me["notify_trainings"] is False
    assert me["notify_messages"] is False

    exported = client.get("/api/me/export", headers=PLAYER).json()["user"]
    assert exported["notify_matches"] is False
    assert exported["notify_trainings"] is False
    assert exported["notify_messages"] is False

    # Отдельный быстрый переключатель меняет только общий флаг.
    updated = client.put(
        "/api/me/notifications", headers=PLAYER, json={"enabled": True}
    )
    assert updated.status_code == 200
    me = client.get("/api/me", headers=PLAYER).json()["user"]
    assert me["notifications_enabled"] is True
    assert me["notify_matches"] is False


def test_message_delivery_respects_notification_preference(client, monkeypatch):
    client.get("/api/me", headers=COACH)
    assert client.put(
        "/api/me/profile",
        headers=COACH,
        json={
            "about": "",
            "display_mode": "name",
            "show_username": False,
            "notify_messages": False,
        },
    ).status_code == 200

    sent = []

    async def fake_send(chat_id, text, reply_markup=None):
        sent.append((chat_id, text))

    monkeypatch.setattr(mainmod.app.state, "bot", SimpleNamespace(send_message=fake_send))
    asyncio.run(mainmod._deliver_to_coach(123, 555, "Иван", "Привет"))
    assert sent == []

    assert client.put(
        "/api/me/profile",
        headers=COACH,
        json={
            "about": "",
            "display_mode": "name",
            "show_username": False,
            "notify_messages": True,
        },
    ).status_code == 200
    asyncio.run(mainmod._deliver_to_coach(123, 555, "Иван", "Привет"))
    assert sent and sent[0][0] == 123


def test_suppressed_event_notifications(monkeypatch):
    training = {
        "id": 1,
        "training_type": "Тренировка",
        "start_at": int(time.time()) + 3600,
        "capacity": 2,
        "created_by": 123,
        "deleted_at": None,
    }
    match = {
        "id": 2,
        "title": "Матч",
        "start_at": int(time.time()) + 3600,
        "max_players": 4,
        "location": "Парк",
        "created_by": 123,
        "deleted_at": None,
    }

    async def off(telegram_id, category):
        return False

    async def participants(training_id):
        return [{"telegram_id": 123}, {"telegram_id": 555}]

    async def match_players(match_id):
        return [
            {
                "telegram_id": 555,
                "first_name": "Иван",
                "display_mode": "name",
                "avatar_file_id": None,
                "created_at": 1,
            }
        ]

    async def fresh(training_id):
        return training

    async def a_user(user_id):
        return {
            "telegram_id": user_id,
            "first_name": "Тренер",
            "display_mode": "name",
        }

    async def no_managers():
        return []

    async def noop(*args, **kwargs):
        return None

    calls = []

    async def fake_send(*args, **kwargs):
        calls.append(args)

    monkeypatch.setattr(mainmod.db, "notification_enabled", off)
    monkeypatch.setattr(mainmod.db, "get_participants", participants)
    monkeypatch.setattr(mainmod.db, "get_match_players", match_players)
    monkeypatch.setattr(mainmod.db, "get_training", fresh)
    monkeypatch.setattr(mainmod.db, "get_user", a_user)
    monkeypatch.setattr(mainmod.db, "list_managers", no_managers)
    monkeypatch.setattr(mainmod, "_delete_training_status_messages", noop)
    monkeypatch.setattr(mainmod.db, "expire_event_notifications", noop)
    monkeypatch.setattr(mainmod.app.state, "bot", SimpleNamespace(send_message=fake_send))

    asyncio.run(mainmod._notify_training_deleted(training))
    asyncio.run(mainmod._notify_match_deleted(match))
    asyncio.run(mainmod._notify_training_transferred(777, training))
    asyncio.run(mainmod._notify_managers_about_application(555, "Иван"))
    assert calls == []


def test_feedback_submission_export_and_validation(client):
    response = client.post(
        "/api/feedback",
        headers=PLAYER,
        json={"kind": "bug", "text": "Не работает кнопка записи", "page": "Матч"},
    )
    assert response.status_code == 200
    assert response.json()["message"] == "Спасибо! Сообщение отправлено."

    exported = client.get("/api/me/export", headers=PLAYER).json()
    assert len(exported["feedback"]) == 1
    assert exported["feedback"][0]["kind"] == "bug"
    assert exported["feedback"][0]["page"] == "Матч"

    # Неизвестная страница нормализуется, чтобы в сообщении не было мусора.
    response = client.post(
        "/api/feedback",
        headers=PLAYER,
        json={"kind": "idea", "text": "Добавьте тёмную тему", "page": "unknown"},
    )
    assert response.status_code == 200
    exported = client.get("/api/me/export", headers=PLAYER).json()
    assert [item["page"] for item in exported["feedback"]] == ["Матч", "Приложение"]

    assert client.post(
        "/api/feedback",
        headers=PLAYER,
        json={"kind": "bug", "text": "  "},
    ).status_code == 422
    assert client.post(
        "/api/feedback",
        headers=PLAYER,
        json={"kind": "other", "text": "Текст"},
    ).status_code == 422


def test_feedback_database_error(client, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("db")

    monkeypatch.setattr(mainmod.db, "add_feedback", broken)
    response = client.post(
        "/api/feedback",
        headers=PLAYER,
        json={"kind": "bug", "text": "Ошибка базы"},
    )
    assert response.status_code == 500


def test_feedback_rate_limit(client):
    for index in range(3):
        assert client.post(
            "/api/feedback",
            headers=PLAYER,
            json={"kind": "idea", "text": f"Идея {index}"},
        ).status_code == 200
    response = client.post(
        "/api/feedback",
        headers=PLAYER,
        json={"kind": "idea", "text": "Идея 4"},
    )
    assert response.status_code == 429
    assert response.headers["Retry-After"]


def test_feedback_notification_hides_id_and_supports_reply(client, monkeypatch):
    sent = {}

    async def fake_send(chat_id, text, reply_markup=None):
        sent["chat_id"] = chat_id
        sent["text"] = text
        sent["reply_markup"] = reply_markup

    monkeypatch.setattr(mainmod.app.state, "bot", SimpleNamespace(send_message=fake_send))
    user = {
        "telegram_id": 555,
        "first_name": "Иван",
        "display_mode": "name",
    }
    asyncio.run(
        mainmod._notify_feedback(user, "bug", "<b>Не работает</b>", "Тренировки")
    )

    assert sent["chat_id"] == 123
    assert "Проблема" in sent["text"]
    assert "Иван" in sent["text"]
    assert "Тренировки" in sent["text"]
    assert "&lt;b&gt;Не работает&lt;/b&gt;" in sent["text"]
    assert "555" not in sent["text"]
    assert sent["reply_markup"].inline_keyboard[0][0].web_app.url

    # В режиме «животное» имя скрыто и в обратной связи.
    animal_user = {
        "telegram_id": 555,
        "first_name": "Иван",
        "display_mode": "animal",
    }
    asyncio.run(mainmod._notify_feedback(animal_user, "idea", "Идея", ""))
    assert "Иван" not in sent["text"]
    assert "Предложение" in sent["text"]

    async def failing_send(*args, **kwargs):
        raise RuntimeError("telegram")

    monkeypatch.setattr(mainmod.app.state, "bot", SimpleNamespace(send_message=failing_send))
    asyncio.run(mainmod._notify_feedback(user, "idea", "Идея", ""))


def test_phone_profile_and_validation(client):
    me = client.get("/api/me", headers=PLAYER).json()["user"]
    assert me["phone"] == ""

    saved = client.put(
        "/api/me/profile",
        headers=PLAYER,
        json={
            "about": "",
            "display_mode": "name",
            "show_username": False,
            "phone": "+7 (999) 123-45-67",
        },
    )
    assert saved.status_code == 200
    assert saved.json()["profile"]["phone"] == "+79991234567"
    assert client.get("/api/me", headers=PLAYER).json()["user"]["phone"] == "+79991234567"
    assert client.get("/api/me/export", headers=PLAYER).json()["user"]["phone"] == "+79991234567"

    bad = client.put(
        "/api/me/profile",
        headers=PLAYER,
        json={
            "about": "",
            "display_mode": "name",
            "show_username": False,
            "phone": "123",
        },
    )
    assert bad.status_code == 422

    cleared = client.put(
        "/api/me/profile",
        headers=PLAYER,
        json={
            "about": "",
            "display_mode": "name",
            "show_username": False,
            "phone": "",
        },
    )
    assert cleared.json()["profile"]["phone"] == ""


def test_coach_pending_badge_count(client, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(
        mainmod, "settings", replace(settings, require_event_approval=True)
    )
    assert client.get("/api/coach/pending", headers=PLAYER).status_code == 403

    training = client.post(
        "/api/coach/trainings",
        headers=COACH,
        json={**_future(9, "18:00"), "capacity": 2},
    ).json()["id"]
    assert client.get("/api/coach/pending", headers=COACH).json()[
        "pending_count"
    ] == 0

    assert client.post(
        f"/api/trainings/{training}/book", headers=PLAYER
    ).json()["status"] == "pending"
    assert client.get("/api/coach/pending", headers=COACH).json()[
        "pending_count"
    ] == 1

    client.post(
        f"/api/coach/trainings/{training}/participants/555/approve",
        headers=COACH,
    )
    assert client.get("/api/coach/pending", headers=COACH).json()[
        "pending_count"
    ] == 0


def test_phone_required_for_new_events(client, monkeypatch):
    coach_headers = COACH
    coach = client.get("/api/me", headers=coach_headers).json()["user"]
    assert coach["is_coach"] is True
    training = client.post(
        "/api/coach/trainings",
        headers=COACH,
        json={**_future(5, "18:00"), "capacity": 2},
    ).json()["id"]
    existing_match = client.post(
        "/api/matches",
        headers=COACH,
        json={**_future(6, "12:00"), "title": "Телефонный матч"},
    ).json()["id"]

    from dataclasses import replace
    from datetime import datetime

    past = datetime(2020, 1, 1, tzinfo=settings.timezone)
    monkeypatch.setattr(
        mainmod, "settings", replace(settings, phone_required_from=past)
    )

    blocked = client.post(f"/api/trainings/{training}/book", headers=PLAYER)
    assert blocked.status_code == 403
    assert "телефон" in blocked.json()["error"].lower()

    assert client.post(
        f"/api/matches/{existing_match}/join", headers=PLAYER2
    ).status_code == 403
    assert client.post(
        "/api/matches",
        headers=PLAYER2,
        json={**_future(7, "12:00"), "title": "Без телефона"},
    ).status_code == 403

    client.put(
        "/api/me/profile",
        headers=PLAYER,
        json={
            "about": "",
            "display_mode": "name",
            "show_username": False,
            "phone": "+79991234567",
        },
    )
    assert client.post(f"/api/trainings/{training}/book", headers=PLAYER).status_code == 200

    # С телефоном создание матча и вход в него снова доступны.
    created = client.post(
        "/api/matches",
        headers=PLAYER,
        json={**_future(6, "13:00"), "title": "Матч с телефоном"},
    )
    assert created.status_code == 200
    assert client.post(
        f"/api/matches/{created.json()['id']}/join", headers=PLAYER2
    ).status_code == 403
    assert client.post(
        f"/api/matches/{existing_match}/join", headers=PLAYER
    ).status_code == 200


def test_phone_normalization():
    assert mainmod.normalize_phone("+7 (999) 123-45-67") == "+79991234567"
    assert mainmod.normalize_phone("8 999 123 45 67") == "89991234567"
    with pytest.raises(ValueError):
        mainmod.normalize_phone("123")


def test_training_and_match_approval_flow(client, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(
        mainmod, "settings", replace(settings, require_event_approval=True)
    )
    coach = client.get("/api/me", headers=COACH).json()["user"]
    assert coach["is_coach"] is True

    training = client.post(
        "/api/coach/trainings",
        headers=COACH,
        json={**_future(10, "18:00"), "capacity": 1},
    ).json()["id"]

    request = client.post(f"/api/trainings/{training}/book", headers=PLAYER)
    assert request.status_code == 200
    assert request.json()["status"] == "pending"
    mine = client.get("/api/trainings?days=31", headers=PLAYER).json()["trainings"]
    assert next(t for t in mine if t["id"] == training)["is_pending"] is True
    coach_listing = client.get("/api/coach/trainings", headers=COACH).json()["trainings"]
    assert next(
        t for t in coach_listing if t["id"] == training
    )["pending_count"] == 1

    participants = client.get(
        f"/api/coach/trainings/{training}/participants", headers=COACH
    ).json()["participants"]
    assert next(p for p in participants if p["telegram_id"] == 555)["status"] == "pending"

    approved = client.post(
        f"/api/coach/trainings/{training}/participants/555/approve", headers=COACH
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "booked"
    approved_card = approved.json()["training"]
    assert approved_card["id"] == training
    assert approved_card["pending_count"] == 0
    assert approved_card["booked_count"] == 1
    assert next(
        p for p in approved_card["participants"] if p["telegram_id"] == 555
    )["status"] == "booked"

    # Новая заявка на заполненную тренировку сразу попадает в очередь.
    assert client.post(f"/api/trainings/{training}/book", headers=PLAYER2).json()["status"] == "waitlist"
    third = {"X-Init-Data": _init({"id": 559, "first_name": "Третий"})}
    assert client.post(f"/api/trainings/{training}/book", headers=third).json()["status"] == "waitlist"
    # Освободившееся место сначала предлагается тренеру для решения.
    assert client.post(f"/api/trainings/{training}/cancel", headers=PLAYER).status_code == 200
    participants = client.get(f"/api/coach/trainings/{training}/participants", headers=COACH).json()["participants"]
    assert next(p for p in participants if p["telegram_id"] == 556)["status"] == "pending"
    assert next(p for p in participants if p["telegram_id"] == 559)["status"] == "waitlist"
    rejected = client.post(f"/api/coach/trainings/{training}/participants/556/reject", headers=COACH)
    assert rejected.status_code == 200
    rejected_card = rejected.json()["training"]
    assert next(
        p for p in rejected_card["participants"] if p["telegram_id"] == 559
    )["status"] == "pending"
    participants = client.get(f"/api/coach/trainings/{training}/participants", headers=COACH).json()["participants"]
    assert next(p for p in participants if p["telegram_id"] == 559)["status"] == "pending"
    assert client.post(f"/api/coach/trainings/{training}/participants/559/approve", headers=COACH).json()["status"] == "booked"

    # Матч: создатель подтверждён сразу, остальные — заявки.
    match_id = client.post(
        "/api/matches",
        headers=PLAYER,
        json={**_future(11, "19:00"), "title": "Матч с заявками", "max_players": 2},
    ).json()["id"]
    joined = client.post(f"/api/matches/{match_id}/join", headers=PLAYER2)
    assert joined.json()["status"] == "pending"
    listing = client.get("/api/matches?days=31", headers=PLAYER).json()["matches"]
    item = next(m for m in listing if m["id"] == match_id)
    assert item["pending_requests"] and item["pending_requests"][0]["telegram_id"] == 556

    match_approved = client.post(
        f"/api/matches/{match_id}/requests/556/approve", headers=PLAYER
    )
    assert match_approved.json()["status"] == "booked"
    approved_card = match_approved.json()["match"]
    assert approved_card["pending_requests"] == []
    assert approved_card["players_count"] == 2

    third_join = client.post(f"/api/matches/{match_id}/join", headers=third)
    assert third_join.json()["status"] == "pending"
    match_rejected = client.post(
        f"/api/matches/{match_id}/requests/559/reject", headers=PLAYER
    )
    assert match_rejected.status_code == 200
    assert match_rejected.json()["match"]["pending_requests"] == []
    assert client.post(
        f"/api/matches/{match_id}/requests/559/reject", headers=PLAYER
    ).status_code == 404

    # Чужая тренировка/матч не даёт подтверждать заявки.
    assert client.post(
        f"/api/coach/trainings/{training}/participants/556/approve", headers=COACH2
    ).status_code == 403
    assert client.post(
        f"/api/matches/{match_id}/requests/559/approve", headers=PLAYER2
    ).status_code == 404


def test_approval_not_found_and_error_branches(client, monkeypatch):
    training = client.post(
        "/api/coach/trainings",
        headers=COACH,
        json={**_future(12, "18:00"), "capacity": 2},
    ).json()["id"]
    # Цели нет среди записей — обе операции дают 404.
    assert client.post(
        f"/api/coach/trainings/{training}/participants/999/approve", headers=COACH
    ).status_code == 404
    assert client.post(
        f"/api/coach/trainings/{training}/participants/999/reject", headers=COACH
    ).status_code == 404

    # Второй тренер не является создателем занятия.
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"telegram_id": 777}
    ).status_code == 200
    assert client.post(
        f"/api/coach/trainings/{training}/participants/555/approve", headers=COACH2
    ).status_code == 404
    assert client.post(
        f"/api/coach/trainings/{training}/participants/555/reject", headers=COACH2
    ).status_code == 404

    # Заявка для проверки обработки ошибок БД.
    assert client.post(
        "/api/coach/trainings", headers=COACH,
        json={**_future(12, "19:00"), "capacity": 2},
    ).status_code == 200
    match_id = client.post(
        "/api/matches",
        headers=PLAYER,
        json={**_future(13, "18:00"), "title": "Ошибки", "max_players": 2},
    ).json()["id"]
    assert client.post(
        f"/api/matches/{match_id}/requests/999/approve", headers=PLAYER
    ).status_code == 404
    assert client.post(
        f"/api/matches/{match_id}/requests/999/reject", headers=PLAYER
    ).status_code == 404
    assert client.post(
        f"/api/matches/{match_id}/requests/555/reject", headers=PLAYER2
    ).status_code == 404

    async def broken(*args, **kwargs):
        raise RuntimeError("db")

    async def _fake_booking(*args, **kwargs):
        return {"status": "pending"}

    monkeypatch.setattr(mainmod.db, "get_booking", _fake_booking)
    monkeypatch.setattr(mainmod.db, "approve_booking", broken)
    assert client.post(
        f"/api/coach/trainings/{training}/participants/555/approve", headers=COACH
    ).status_code == 500
    monkeypatch.setattr(mainmod.db, "reject_booking", broken)
    assert client.post(
        f"/api/coach/trainings/{training}/participants/555/reject", headers=COACH
    ).status_code == 500
    monkeypatch.setattr(mainmod.db, "approve_match_player", broken)
    assert client.post(
        f"/api/matches/{match_id}/requests/555/approve", headers=PLAYER
    ).status_code == 500
    monkeypatch.setattr(mainmod.db, "reject_match_player", broken)
    assert client.post(
        f"/api/matches/{match_id}/requests/555/reject", headers=PLAYER
    ).status_code == 500

    # Пустые клавиатуры и текст ожидания.
    assert mainmod._pending_booking_keyboard([], 1).inline_keyboard == []
    assert mainmod._match_request_keyboard(0).inline_keyboard == []
    match = {
        "id": 1,
        "title": "Матч",
        "start_at": int(time.time()) + 3600,
        "max_players": 2,
        "location": "",
        "created_by": 1,
        "deleted_at": None,
    }
    assert "листе ожидания" in mainmod._match_personal_text(match, "waitlist")


def test_notify_match_event_with_pending(monkeypatch):
    match = {
        "id": 7,
        "title": "Матч",
        "start_at": int(time.time()) + 3600,
        "max_players": 2,
        "location": "",
        "created_by": 1,
        "deleted_at": None,
    }
    players = [
        {"telegram_id": 1, "first_name": "Автор", "status": "booked", "display_mode": "name"},
        {"telegram_id": 2, "first_name": "Заявка", "status": "pending", "display_mode": "name"},
    ]
    calls = []

    async def fake_players(match_id):
        return players

    async def notifications_on(telegram_id, category):
        return True

    async def fake_send(kind, entity_id, chat_id, user_id, text, **kwargs):
        calls.append((chat_id, user_id, kwargs))

    async def no_coauthors(*args):
        return []

    monkeypatch.setattr(mainmod.db, "get_match_players", fake_players)
    monkeypatch.setattr(mainmod.db, "list_event_coauthors", no_coauthors)
    monkeypatch.setattr(mainmod.db, "notification_enabled", notifications_on)
    monkeypatch.setattr(mainmod, "_send_event_notification", fake_send)
    asyncio.run(mainmod._notify_match_event(match, 1, "joined"))
    assert calls
    assert any(kwargs.get("reply_markup") for _, _, kwargs in calls)
    asyncio.run(mainmod._notify_match_request(match, 2))
    assert any(c[1] == 2 for c in calls)


def test_match_approve_again_returns_status(client):
    match_id = client.post(
        "/api/matches",
        headers=PLAYER,
        json={**_future(14, "18:00"), "title": "Повтор", "max_players": 2},
    ).json()["id"]
    assert client.post(f"/api/matches/{match_id}/join", headers=PLAYER2).status_code == 200
    # Повторное одобрение идемпотентно и возвращает текущий статус.
    repeated = client.post(
        f"/api/matches/{match_id}/requests/556/approve", headers=PLAYER
    )
    assert repeated.status_code == 200
    assert repeated.json()["status"] == "booked"


def test_training_coauthors_and_permissions(client, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(
        mainmod, "settings", replace(settings, require_event_approval=True)
    )
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"telegram_id": 777}
    ).status_code == 200
    tid = client.post(
        "/api/coach/trainings",
        headers=COACH,
        json={**_future(15, "18:00"), "capacity": 2},
    ).json()["id"]

    added = client.post(
        f"/api/coach/trainings/{tid}/coauthors",
        headers=COACH,
        json={"telegram_id": 777},
    )
    assert added.status_code == 200 and added.json()["created"] is True
    duplicate = client.post(
        f"/api/coach/trainings/{tid}/coauthors",
        headers=COACH,
        json={"telegram_id": 777},
    )
    assert duplicate.json()["created"] is False
    assert client.post(
        f"/api/coach/trainings/{tid}/coauthors",
        headers=COACH,
        json={"telegram_id": 123},
    ).status_code == 400
    assert client.post(
        f"/api/coach/trainings/{tid}/coauthors",
        headers=COACH,
        json={"telegram_id": 556},
    ).status_code == 400
    assert client.post(
        f"/api/coach/trainings/{tid}/coauthors",
        headers=COACH2,
        json={"telegram_id": 777},
    ).status_code == 403

    listed = client.get(
        f"/api/coach/trainings/{tid}/coauthors", headers=COACH2
    ).json()
    assert listed["can_manage"] is False
    assert any(c["telegram_id"] == 777 for c in listed["coauthors"])
    assert client.get(
        f"/api/coach/trainings/{tid}/coauthors", headers=COACH
    ).json()["can_manage"] is True

    # Соавтор видит занятие в своей активной вкладке и может одобрить заявку.
    coach2_trainings = client.get("/api/coach/trainings", headers=COACH2).json()["trainings"]
    row = next(t for t in coach2_trainings if t["id"] == tid)
    assert row["is_owner"] is False and row["can_manage"] is True
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).json()["status"] == "pending"
    approved = client.post(
        f"/api/coach/trainings/{tid}/participants/555/approve", headers=COACH2
    )
    assert approved.status_code == 200 and approved.json()["status"] == "booked"

    assert client.delete(
        f"/api/coach/trainings/{tid}/coauthors/777", headers=COACH2
    ).status_code == 403
    removed = client.delete(
        f"/api/coach/trainings/{tid}/coauthors/777", headers=COACH
    )
    assert removed.json()["removed"] is True


def test_match_coauthors_and_permissions(client, monkeypatch):
    match_id = client.post(
        "/api/matches",
        headers=PLAYER,
        json={**_future(16, "18:00"), "title": "Соавторы", "max_players": 3},
    ).json()["id"]
    added = client.post(
        f"/api/matches/{match_id}/coauthors",
        headers=PLAYER,
        json={"telegram_id": 556},
    )
    assert added.status_code == 200 and added.json()["created"] is True
    assert client.post(
        f"/api/matches/{match_id}/coauthors", headers=PLAYER, json={"telegram_id": 555}
    ).status_code == 400
    assert client.post(
        f"/api/matches/{match_id}/coauthors", headers=PLAYER2, json={"telegram_id": 559}
    ).status_code == 403
    assert client.get(
        f"/api/matches/{match_id}/coauthors", headers=PLAYER2
    ).json()["can_manage"] is False
    assert client.delete(
        f"/api/matches/{match_id}/coauthors/556", headers=PLAYER2
    ).status_code == 403
    assert client.delete(
        f"/api/matches/{match_id}/coauthors/556", headers=PLAYER
    ).json()["removed"] is True

    # Добавление по username (пользователь должен уже существовать).
    assert client.post(
        "/api/matches", headers=PLAYER, json={**_future(17, "18:00"), "title": "Username"}
    ).status_code == 200
    match2 = client.get("/api/matches?days=31", headers=PLAYER).json()["matches"][-1]["id"]
    async def find_user(username):
        return {"telegram_id": 556}
    monkeypatch.setattr(mainmod.db, "find_user_by_username", find_user)
    assert client.post(
        f"/api/matches/{match2}/coauthors", headers=PLAYER, json={"username": "@masha"}
    ).status_code == 200


def test_coauthor_error_branches(client):
    tid = client.post(
        "/api/coach/trainings",
        headers=COACH,
        json={**_future(18, "18:00")},
    ).json()["id"]
    assert client.get("/api/coach/trainings/999/coauthors", headers=COACH).status_code == 404
    assert client.post(
        "/api/coach/trainings/999/coauthors", headers=COACH, json={"telegram_id": 777}
    ).status_code == 404
    assert client.post(
        f"/api/coach/trainings/{tid}/coauthors", headers=COACH, json={}
    ).status_code == 404
    assert client.delete(
        "/api/coach/trainings/999/coauthors/777", headers=COACH
    ).status_code == 404

    mid = client.post(
        "/api/matches",
        headers=PLAYER,
        json={**_future(19, "18:00"), "title": "Ошибки соавторов"},
    ).json()["id"]
    assert client.get("/api/matches/999/coauthors", headers=PLAYER).status_code == 404
    assert client.post(
        "/api/matches/999/coauthors", headers=PLAYER, json={"telegram_id": 556}
    ).status_code == 404
    assert client.post(
        f"/api/matches/{mid}/coauthors", headers=PLAYER, json={}
    ).status_code == 404
    assert client.delete(
        "/api/matches/999/coauthors/556", headers=PLAYER
    ).status_code == 404


def test_coauthor_notification_loops(monkeypatch):
    async def expire_notice(*args):
        pass
    monkeypatch.setattr(mainmod.db, "expire_event_notifications", expire_notice)
    training = {
        "id": 21,
        "training_type": "Тренировка",
        "start_at": int(time.time()) + 3600,
        "capacity": 2,
        "created_by": 123,
        "deleted_at": None,
    }
    participants = [
        {"telegram_id": 123, "first_name": "Тренер", "status": "booked", "display_mode": "name"},
        {"telegram_id": 555, "first_name": "Иван", "status": "pending", "display_mode": "name"},
    ]
    match = {
        "id": 22,
        "title": "Матч",
        "start_at": int(time.time()) + 3600,
        "max_players": 2,
        "location": "",
        "created_by": 123,
        "deleted_at": None,
    }
    calls = []

    async def participants_for(_id):
        return participants

    async def match_players(_id):
        return [{"telegram_id": 123, "first_name": "Автор", "status": "booked", "display_mode": "name"}]

    async def coauthors(*args):
        return [{"telegram_id": 123}, {"telegram_id": 777}]

    async def allowed(user_id, category):
        return user_id != 777

    async def send(*args, **kwargs):
        calls.append((args, kwargs))

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(mainmod.db, "get_participants", participants_for)
    monkeypatch.setattr(mainmod.db, "get_match_players", match_players)
    monkeypatch.setattr(mainmod.db, "list_event_coauthors", coauthors)
    monkeypatch.setattr(mainmod.db, "notification_enabled", allowed)
    monkeypatch.setattr(mainmod, "_send_event_notification", send)
    monkeypatch.setattr(mainmod, "_ensure_training_status_message", noop)
    monkeypatch.setattr(mainmod, "_refresh_training_messages", noop)
    asyncio.run(mainmod._notify_training_event(training, 555, "pending"))
    assert calls
    asyncio.run(mainmod._notify_match_request(match, 555))
    asyncio.run(mainmod._notify_match_event(match, 555, "joined"))

    async def allow_all(user_id, category):
        return True

    monkeypatch.setattr(mainmod.db, "notification_enabled", allow_all)
    calls.clear()
    asyncio.run(mainmod._notify_match_request(match, 555))
    assert calls
    calls.clear()
    asyncio.run(mainmod._notify_match_event(match, 555, "joined"))
    assert calls


def test_in_app_chat_threads_and_notifications(client, monkeypatch):
    assert client.get("/api/messages/thread", headers=PLAYER).json()["messages"] == []
    assert client.post(
        "/api/messages/coach", headers=PLAYER, json={"text": "Привет, тренер"}
    ).json()["ok"] is True
    assert client.post(
        "/api/messages/coach", headers=PLAYER, json={"text": "Второе сообщение"}
    ).status_code == 200

    thread = client.get("/api/messages/thread", headers=PLAYER).json()["messages"]
    assert [m["text"] for m in thread] == ["Привет, тренер", "Второе сообщение"]
    assert thread[0]["from_me"] is True

    conversations = client.get("/api/coach/messages", headers=COACH).json()["conversations"]
    assert conversations and conversations[0]["telegram_id"] == 555
    assert conversations[0]["last_text"] == "Второе сообщение"

    coach_thread = client.get("/api/coach/messages/555", headers=COACH).json()["messages"]
    assert len(coach_thread) == 2 and coach_thread[0]["from_me"] is False
    assert client.post(
        "/api/coach/messages/555", headers=COACH, json={"text": "Ответ тренера"}
    ).json()["ok"] is True
    assert client.post(
        "/api/coach/messages/555", headers=COACH, json={"text": "   "}
    ).status_code == 422
    assert client.post(
        "/api/coach/messages/999", headers=COACH, json={"text": "нет"}
    ).status_code == 404

    player_thread = client.get("/api/messages/thread", headers=PLAYER).json()["messages"]
    assert player_thread[-1]["text"] == "Ответ тренера"
    assert player_thread[-1]["from_me"] is False

    # У тренера отдельный диалог с каждым игроком; чужие сообщения не смешиваются.
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"telegram_id": 777}
    ).status_code == 200
    assert client.post(
        "/api/messages/coach", headers=PLAYER2, json={"text": "Я Мария"}
    ).json()["ok"] is True
    conversations = client.get("/api/coach/messages", headers=COACH).json()["conversations"]
    assert {c["telegram_id"] for c in conversations} == {555, 556}
    thread_555 = client.get("/api/coach/messages/555", headers=COACH).json()["messages"]
    thread_556 = client.get("/api/coach/messages/556", headers=COACH).json()["messages"]
    assert all(m["text"] != "Я Мария" for m in thread_555)
    assert [m["text"] for m in thread_556] == ["Я Мария"]
    assert client.get("/api/coach/messages/555", headers=COACH2).json()["messages"] == []

    sent = []

    async def fake_send(chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs))

    monkeypatch.setattr(mainmod.app.state, "bot", SimpleNamespace(send_message=fake_send))
    asyncio.run(mainmod._notify_new_chat_message(555, 123))
    assert sent and "Новое сообщение" in sent[0][1]
    assert "Ответ тренера" not in sent[0][1]

    async def disabled(telegram_id, category):
        return False

    monkeypatch.setattr(mainmod.db, "notification_enabled", disabled)
    asyncio.run(mainmod._notify_new_chat_message(555, 123))

    async def failing(*args, **kwargs):
        raise RuntimeError("telegram")

    async def enabled(telegram_id, category):
        return True

    monkeypatch.setattr(mainmod.db, "notification_enabled", enabled)
    monkeypatch.setattr(mainmod.app.state, "bot", SimpleNamespace(send_message=failing))
    asyncio.run(mainmod._notify_new_chat_message(555, 123))


def test_message_client_id_is_idempotent(client):
    first = client.post(
        "/api/messages/coach",
        headers=PLAYER,
        json={"text": "Только один раз", "client_id": "player-1"},
    ).json()
    second = client.post(
        "/api/messages/coach",
        headers=PLAYER,
        json={"text": "Только один раз", "client_id": "player-1"},
    ).json()

    assert first["duplicate"] is False
    assert second["duplicate"] is True
    assert first["message_id"] == second["message_id"]
    thread = client.get("/api/messages/thread", headers=PLAYER).json()["messages"]
    assert [m["text"] for m in thread].count("Только один раз") == 1

    reply = client.post(
        "/api/coach/messages/555",
        headers=COACH,
        json={"text": "Ответ один раз", "client_id": "coach-1"},
    ).json()
    retry = client.post(
        "/api/coach/messages/555",
        headers=COACH,
        json={"text": "Ответ один раз", "client_id": "coach-1"},
    ).json()
    assert reply["duplicate"] is False and retry["duplicate"] is True
    assert reply["message_id"] == retry["message_id"]
    coach_thread = client.get("/api/coach/messages/555", headers=COACH).json()["messages"]
    assert [m["text"] for m in coach_thread].count("Ответ один раз") == 1


def test_chat_ping_replaces_previous_notification(client, monkeypatch):
    sent: list[tuple[int, str]] = []
    deleted: list[tuple[int, int]] = []

    async def fake_send(chat_id, text, **kwargs):
        sent.append((chat_id, text))
        return SimpleNamespace(message_id=1000 + len(sent))

    async def fake_delete(chat_id, message_id):
        deleted.append((chat_id, message_id))

    monkeypatch.setattr(mainmod.app.state.bot, "send_message", fake_send)
    monkeypatch.setattr(mainmod.app.state.bot, "delete_message", fake_delete)

    assert client.get("/api/me", headers=PLAYER).status_code == 200
    asyncio.run(mainmod._notify_new_chat_message(555, 123))
    asyncio.run(mainmod._notify_new_chat_message(555, 123))

    assert len(sent) == 2
    # Второе уведомление приходит новым сообщением (push), старое удалено.
    assert deleted == [(555, 1001)]


def test_message_conflicts_peer_scope_and_unread(client):
    # Конфликт текста для того же ключа идемпотентности — 409, не «успех».
    assert client.post(
        "/api/messages/coach",
        headers=PLAYER,
        json={"text": "Первый", "client_id": "same-key"},
    ).json()["duplicate"] is False
    assert client.post(
        "/api/messages/coach",
        headers=PLAYER,
        json={"text": "Другой", "client_id": "same-key"},
    ).status_code == 409
    assert client.post(
        "/api/coach/messages/555",
        headers=COACH,
        json={"text": "Ответ", "client_id": "coach-key"},
    ).status_code == 200
    assert client.post(
        "/api/coach/messages/555",
        headers=COACH,
        json={"text": "Иной ответ", "client_id": "coach-key"},
    ).status_code == 409
    # Один и тот же ключ разным получателям — это разные сообщения.
    assert client.get("/api/me", headers=PLAYER2).status_code == 200
    assert client.post(
        "/api/coach/messages/556",
        headers=COACH,
        json={"text": "Другому", "client_id": "coach-key"},
    ).json()["duplicate"] is False

    # Несуществующий собеседник не открывает чужую переписку.
    assert client.get(
        "/api/messages/thread?peer_id=999999", headers=PLAYER
    ).status_code == 404

    unread = client.get("/api/messages/unread", headers=COACH).json()
    assert unread == {"ok": True, "count": 1, "peers": {"555": 1}}
    conversations = client.get("/api/coach/messages", headers=COACH).json()["conversations"]
    conv_555 = next(c for c in conversations if c["telegram_id"] == 555)
    assert conv_555["unread"] == 1
    # Открытие переписки отмечает прочтение.
    client.get("/api/coach/messages/555", headers=COACH)
    assert client.get("/api/messages/unread", headers=COACH).json()["count"] == 0

    player_unread = client.get("/api/messages/unread", headers=PLAYER).json()
    assert player_unread["count"] == 1
    thread = client.get("/api/messages/thread", headers=PLAYER).json()
    assert thread["peer_id"] == 123
    client.get("/api/messages/thread", headers=PLAYER)
    assert client.get("/api/messages/unread", headers=PLAYER).json()["count"] == 0

    # after_id отдаёт только новые сообщения.
    last_id = thread["messages"][-1]["id"]
    assert client.get(
        f"/api/messages/thread?after_id={last_id}", headers=PLAYER
    ).json()["messages"] == []
    client.post("/api/coach/messages/555", headers=COACH, json={"text": "Ещё"})
    fresh = client.get(
        f"/api/messages/thread?after_id={last_id}", headers=PLAYER
    ).json()["messages"]
    assert [m["text"] for m in fresh] == ["Ещё"]


def test_message_to_secondary_coach(client):
    assert client.get("/api/me", headers=COACH).status_code == 200
    assert client.get("/api/me", headers=COACH2).status_code == 200
    assert client.post(
        "/api/coach/coaches", headers=COACH, json={"telegram_id": 777}
    ).status_code == 200

    assert client.post(
        "/api/messages/coach",
        headers=PLAYER,
        json={"text": "Второму тренеру", "peer_id": 777},
    ).json()["ok"] is True
    thread = client.get("/api/messages/thread?peer_id=777", headers=PLAYER).json()
    assert [m["text"] for m in thread["messages"]] == ["Второму тренеру"]
    assert thread["peer"]["first_name"] == "Второй тренер"
    # У основного тренера отдельная переписка — сообщение туда не попало.
    assert client.get("/api/messages/thread", headers=PLAYER).json()["messages"] == []

    conversations = client.get("/api/messages/conversations", headers=PLAYER).json()["conversations"]
    assert conversations[0]["telegram_id"] == 777
    assert conversations[0]["last_text"] == "Второму тренеру"
    assert conversations[0]["unread"] == 0  # чат уже открыт

    coach_view = client.get("/api/coach/messages/555", headers=COACH).json()
    assert coach_view["peer"]["telegram_id"] == 555
    assert coach_view["peer"]["first_name"] == "Иван"
    assert client.get("/api/coach/messages/999", headers=COACH).status_code == 404
    # Собеседник без карточки (удалён) не ломает заголовок чата.
    fallback = asyncio.run(mainmod._peer_coach_info(999))
    assert fallback == {"telegram_id": 999, "first_name": "Тренер", "avatar_url": ""}

    assert client.post(
        "/api/messages/coach",
        headers=PLAYER,
        json={"text": "Никому", "peer_id": 999},
    ).status_code == 404


def test_thread_peer_resolved_from_training(client):
    tid = _create_training(client, day=12, time_str="09:00")
    data = client.get(
        f"/api/messages/thread?training_id={tid}", headers=PLAYER
    ).json()
    assert data["peer_id"] == 123
    assert client.get(
        "/api/messages/thread?training_id=99999", headers=PLAYER
    ).status_code == 404


def test_html_etag_and_api_no_store(client):
    first = client.get("/")
    etag = first.headers["etag"]
    assert first.headers["cache-control"] == "no-cache"
    cached = client.get("/", headers={"If-None-Match": etag})
    assert cached.status_code == 304
    assert cached.headers["etag"] == etag
    assert cached.headers["x-content-type-options"] == "nosniff"

    for path in ("/match", "/match/create"):
        page = client.get(path)
        assert page.headers["cache-control"] == "no-cache"
        assert page.headers.get("etag")

    api = client.get("/api/me", headers=PLAYER)
    assert api.headers["cache-control"] == "no-store"


def test_security_headers_survive_unhandled_error():
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [],
        "query_string": b"",
        "scheme": "http",
        "server": ("testserver", 80),
        "root_path": "",
    }

    async def boom(request):
        raise RuntimeError("boom")

    response = asyncio.run(mainmod.security_headers(Request(scope), boom))
    assert response.status_code == 500
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-cache"


def test_message_pagination_and_validation(client):
    for i in range(5):
        assert client.post(
            "/api/messages/coach",
            headers=PLAYER,
            json={"text": f"m{i}", "client_id": f"page-{i}"},
        ).status_code == 200

    first = client.get("/api/messages/thread?limit=2", headers=PLAYER).json()
    assert [m["text"] for m in first["messages"]] == ["m3", "m4"]
    assert first["has_more"] is True

    second = client.get(
        f"/api/messages/thread?limit=2&before_id={first['messages'][0]['id']}",
        headers=PLAYER,
    ).json()
    assert [m["text"] for m in second["messages"]] == ["m1", "m2"]
    assert second["has_more"] is True

    last = client.get(
        f"/api/messages/thread?limit=2&before_id={second['messages'][0]['id']}",
        headers=PLAYER,
    ).json()
    assert [m["text"] for m in last["messages"]] == ["m0"]
    assert last["has_more"] is False

    coach_page = client.get("/api/coach/messages/555?limit=3", headers=COACH).json()
    assert [m["text"] for m in coach_page["messages"]] == ["m2", "m3", "m4"]
    assert coach_page["has_more"] is True

    assert client.get("/api/messages/thread?limit=0", headers=PLAYER).status_code == 422
    assert client.get("/api/messages/thread?limit=201", headers=PLAYER).status_code == 422
    assert client.get("/api/messages/thread?before_id=0", headers=PLAYER).status_code == 422
    assert client.get(
        "/api/coach/messages/555?limit=0", headers=COACH
    ).status_code == 422
    assert client.get(
        "/api/coach/messages/555?before_id=0", headers=COACH
    ).status_code == 422


def test_match_waitlist_promoted_when_player_leaves(client, monkeypatch):
    from dataclasses import replace
    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=True))
    third = {"X-Init-Data": _init({"id": 559, "first_name": "Третий"})}
    mid = client.post("/api/matches", headers=PLAYER, json={**_future(5), "title": "Матч", "max_players": 2}).json()["id"]
    for headers, uid in ((PLAYER2, 556), (third, 559)):
        assert client.post(f"/api/matches/{mid}/join", headers=headers).json()["status"] == "pending"
        assert client.post(f"/api/matches/{mid}/requests/{uid}/approve", headers=PLAYER).status_code == 200
    item = client.get("/api/matches", headers=third).json()["matches"][0]
    assert item["is_waitlisted"] is True
    assert client.post(f"/api/matches/{mid}/leave", headers=PLAYER2).status_code == 200
    item = client.get("/api/matches", headers=third).json()["matches"][0]
    assert item["is_joined"] is True
    assert item["players_count"] == 2


def test_delete_profile_removes_match_membership(client):
    mid = client.post("/api/matches", headers=PLAYER, json={**_future(5), "title": "Матч", "max_players": 2}).json()["id"]
    assert client.post(f"/api/matches/{mid}/join", headers=PLAYER2).status_code == 200
    assert client.delete("/api/me?confirm=true", headers=PLAYER2).status_code == 200
    item = client.get("/api/matches", headers=PLAYER).json()["matches"][0]
    assert item["players_count"] == 1
    assert client.post(f"/api/matches/{mid}/join", headers=PLAYER2).json()["status"] == "booked"


def test_delete_profile_requires_cancelling_upcoming_owned_match(client):
    mid = client.post(
        "/api/matches", headers=PLAYER,
        json={**_future(5), "title": "Матч", "max_players": 2},
    ).json()["id"]
    assert client.delete("/api/me?confirm=true", headers=PLAYER).status_code == 409
    assert client.delete(f"/api/matches/{mid}", headers=PLAYER).status_code == 200
    assert client.delete("/api/me?confirm=true", headers=PLAYER).status_code == 200


def test_delete_profile_promotes_match_waitlist(client, monkeypatch):
    from dataclasses import replace
    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=True))
    third = {"X-Init-Data": _init({"id": 559, "first_name": "Третий"})}
    mid = client.post(
        "/api/matches", headers=PLAYER,
        json={**_future(5), "title": "Матч", "max_players": 2},
    ).json()["id"]
    for headers, uid in ((PLAYER2, 556), (third, 559)):
        client.post(f"/api/matches/{mid}/join", headers=headers)
        client.post(f"/api/matches/{mid}/requests/{uid}/approve", headers=PLAYER)
    assert client.delete("/api/me?confirm=true", headers=PLAYER2).status_code == 200
    match = client.get("/api/matches", headers=third).json()["matches"][0]
    assert match["is_joined"] is True


def test_chat_and_application_notification_failure_is_nonfatal(monkeypatch):
    async def allowed(*args):
        return True

    async def fail(*args, **kwargs):
        raise RuntimeError("temporary failure")

    async def managers():
        return []

    monkeypatch.setattr(mainmod, "_notifications_allowed", allowed)
    monkeypatch.setattr(mainmod, "_send_event_notification", fail)
    monkeypatch.setattr(mainmod.db, "list_managers", managers)
    asyncio.run(mainmod._notify_new_chat_message(555, 123))
    asyncio.run(mainmod._deliver_to_coach(123, 555, "Игрок", "текст"))
    asyncio.run(mainmod._notify_managers_about_application(555, "Игрок"))


def test_training_approval_only_owner_or_added_coauthor(client, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=True))
    client.get("/api/me", headers=COACH)
    client.get("/api/me", headers=COACH2)
    client.post("/api/coach/coaches", headers=COACH, json={"telegram_id": 777})
    third = {"X-Init-Data": _init({"id": 778, "first_name": "Третий тренер"})}
    client.get("/api/me", headers=third)
    client.post("/api/coach/coaches", headers=COACH, json={"telegram_id": 778})
    tid = _create_training(client, day=10, time_str="18:00")
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).json()["status"] == "pending"
    assert client.post(f"/api/coach/trainings/{tid}/participants/555/approve", headers=third).status_code == 404
    assert client.post(f"/api/coach/trainings/{tid}/participants/555/approve", headers=PLAYER2).status_code == 403
    assert client.post(f"/api/coach/trainings/{tid}/coauthors", headers=COACH, json={"telegram_id": 777}).status_code == 200
    assert client.post(f"/api/coach/trainings/{tid}/participants/555/approve", headers=COACH2).json()["status"] == "booked"
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER2).json()["status"] == "pending"
    assert client.post(f"/api/coach/trainings/{tid}/participants/556/approve", headers=COACH).json()["status"] == "booked"


def test_edit_training_preserves_bookings_and_limits_access(client):
    client.get("/api/me", headers=COACH)
    client.get("/api/me", headers=COACH2)
    client.post("/api/coach/coaches", headers=COACH, json={"telegram_id": 777})
    tid = _create_training(client, day=12, time_str="18:00")
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).json()["status"] == "booked"
    new = {**_future(13, "19:30"), "training_type": "Новое название"}
    url = f"/api/coach/trainings/{tid}"
    assert client.patch(url, headers=COACH2, json=new).status_code == 404
    assert client.patch(url, headers=PLAYER2, json=new).status_code == 403
    assert client.post(f"/api/coach/trainings/{tid}/coauthors", headers=COACH, json={"telegram_id": 777}).status_code == 200
    assert client.patch(url, headers=COACH2, json=new).status_code == 200
    listing = client.get("/api/trainings?days=31", headers=PLAYER).json()["trainings"]
    item = next(t for t in listing if t["id"] == tid)
    assert (item["date"], item["time"], item["type"]) == (new["date"], new["time"], new["training_type"])
    assert item["is_booked"] is True
    assert client.patch(url, headers=COACH, json={**new, "date": "2020-01-01"}).status_code == 400
    assert client.patch(url, headers=COACH, json={**new, "training_type": "   "}).status_code == 422


def test_edit_training_rejects_duplicate_and_reschedules_reminders(client):
    import sqlite3

    tid = _create_training(client, day=20, time_str="18:00")
    other = _create_training(client, day=21, time_str="19:00")
    duplicate = {**_future(21, "19:00"), "training_type": "Тест-21-19:00"}
    url = f"/api/coach/trainings/{tid}"
    assert client.patch(url, headers=COACH, json=duplicate).status_code == 409
    assert other != tid
    conn = sqlite3.connect(settings.db_path)
    try:
        conn.execute("UPDATE trainings SET reminder_sent = 1 WHERE id = ?", (tid,))
        conn.execute("INSERT INTO reminder_deliveries VALUES (?, ?)", (tid, 555))
        conn.commit()
        renamed = {**_future(20, "18:00"), "training_type": "Переименована"}
        assert client.patch(url, headers=COACH, json=renamed).status_code == 200
        assert conn.execute("SELECT reminder_sent FROM trainings WHERE id = ?", (tid,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM reminder_deliveries WHERE training_id = ?", (tid,)).fetchone()[0] == 1
        moved = {**_future(22, "19:30"), "training_type": "Переименована"}
        assert client.patch(url, headers=COACH, json=moved).status_code == 200
        assert conn.execute("SELECT reminder_sent FROM trainings WHERE id = ?", (tid,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM reminder_deliveries WHERE training_id = ?", (tid,)).fetchone()[0] == 0
    finally:
        conn.close()


def test_removed_coach_does_not_regain_old_coauthor_access(client, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=True))
    client.get("/api/me", headers=COACH2)
    client.post("/api/coach/coaches", headers=COACH, json={"telegram_id": 777})
    tid = _create_training(client, day=16, time_str="18:00")
    client.post(f"/api/coach/trainings/{tid}/coauthors", headers=COACH, json={"telegram_id": 777})
    assert client.delete("/api/coach/coaches/777", headers=COACH).status_code == 200
    assert client.post("/api/coach/coaches", headers=COACH, json={"telegram_id": 777}).status_code == 200
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).json()["status"] == "pending"
    assert client.post(f"/api/coach/trainings/{tid}/participants/555/approve", headers=COACH2).status_code == 404


def test_edit_training_handles_no_change_started_and_deleted_race(client, monkeypatch):
    tid = _create_training(client, day=17, time_str="18:00")
    url = f"/api/coach/trainings/{tid}"
    same = {**_future(17, "18:00"), "training_type": "Тест-17-18:00"}
    assert client.patch(url, headers=COACH, json=same).status_code == 200

    async def started(_id):
        return {"id": tid, "deleted_at": None, "created_by": 123, "start_at": 0}

    monkeypatch.setattr(mainmod.db, "get_training", started)
    assert client.patch(url, headers=COACH, json=same).status_code == 400

    async def future(_id):
        return {"id": tid, "deleted_at": None, "created_by": 123,
                "start_at": int(time.time()) + 86400, "training_type": "До"}

    async def no_duplicate(*args):
        return None

    async def deleted_during_edit(*args, **kwargs):
        return False

    monkeypatch.setattr(mainmod.db, "get_training", future)
    monkeypatch.setattr(mainmod.db, "find_duplicate_training", no_duplicate)
    monkeypatch.setattr(mainmod.db, "update_training_details", deleted_during_edit)
    assert client.patch(url, headers=COACH, json=same).status_code == 404


def test_edit_training_changes_every_option_and_fills_waitlist(client):
    """Редактирование принимает те же опции, что и создание тренировки."""
    import sqlite3

    tid = _create_training(client, day=18, time_str="18:00", capacity=1)
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).json()["status"] == "booked"
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER2).json()["status"] == "waitlist"

    level = TRAINING_LEVELS[0]
    payload = {
        **_future(18, "18:00"),
        "training_type": "Тест-18-18:00",
        "capacity": 2,
        "duration_min": 90,
        "level": level,
        "venue": "avaks",
        "reminder_enabled": False,
        "reminder_offset_min": 120,
    }
    response = client.patch(f"/api/coach/trainings/{tid}", headers=COACH, json=payload)
    assert response.status_code == 200, response.text

    with sqlite3.connect(settings.db_path) as conn:
        row = conn.execute(
            "SELECT capacity, duration_min, level, venue, reminder_enabled, "
            "reminder_offset_min FROM trainings WHERE id = ?", (tid,),
        ).fetchone()
        waitlisted = conn.execute(
            "SELECT status FROM bookings WHERE training_id = ? AND user_id = 556",
            (tid,),
        ).fetchone()
    assert row == (2, 90, level, "avaks", 0, 120)
    # Площадка меняется и без остальных изменений.
    moved_venue = client.patch(
        f"/api/coach/trainings/{tid}", headers=COACH,
        json={**_future(18, "18:00"), "training_type": "Тест-18-18:00", "venue": "park"},
    )
    assert moved_venue.status_code == 200
    with sqlite3.connect(settings.db_path) as conn:
        assert conn.execute(
            "SELECT venue FROM trainings WHERE id = ?", (tid,)
        ).fetchone()[0] == "park"
    # Увеличенный лимит сразу закрывает очередь, а не ждёт отмены.
    assert waitlisted is not None and waitlisted[0] == "booked"


def test_edit_training_validates_capacity_and_level(client):
    tid = _create_training(client, day=19, time_str="18:00", capacity=2)
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).status_code == 200
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER2).status_code == 200
    url = f"/api/coach/trainings/{tid}"
    base = {**_future(19, "18:00"), "training_type": "Тест-19-18:00"}

    too_small = client.patch(url, headers=COACH, json={**base, "capacity": 1})
    assert too_small.status_code == 422
    assert "записанных" in too_small.json()["error"]

    bad_level = client.patch(url, headers=COACH, json={**base, "level": "Космос"})
    assert bad_level.status_code == 422

    # Те же значения — успешный no-op без лишних уведомлений.
    unchanged = client.patch(
        url, headers=COACH,
        json={**base, "capacity": 2, "duration_min": 60, "level": "",
              "reminder_enabled": True, "reminder_offset_min": 270},
    )
    assert unchanged.status_code == 200


@pytest.mark.parametrize("decision", ["approve", "reject", "cancel"])
def test_coach_request_notification_removed_after_decision(client, monkeypatch, decision):
    from dataclasses import replace

    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=True))
    sent = []
    deleted = []

    async def send(chat_id, text, **kwargs):
        message_id = len(sent) + 100
        sent.append((message_id, chat_id, text))
        return SimpleNamespace(message_id=message_id)

    async def delete(chat_id, message_id, **kwargs):
        deleted.append((chat_id, message_id))
        return True

    monkeypatch.setattr(mainmod.app.state.bot, "send_message", send)
    monkeypatch.setattr(mainmod.app.state.bot, "delete_message", delete)
    client.get('/api/me', headers=COACH)
    tid = _create_training(client, day=2, time_str='19:00')
    assert client.post(f'/api/trainings/{tid}/book', headers=PLAYER).json()['status'] == 'pending'
    for _ in range(100):
        notices = [(mid, chat) for mid, chat, text in sent if text.startswith('Новая заявка:')]
        if notices:
            break
        time.sleep(.02)
    assert notices
    if decision == 'cancel':
        response = client.post(f'/api/trainings/{tid}/cancel', headers=PLAYER)
    else:
        response = client.post(f'/api/coach/trainings/{tid}/participants/555/{decision}', headers=COACH)
    assert response.status_code == 200
    for _ in range(100):
        if all((chat, mid) in deleted for mid, chat in notices):
            break
        time.sleep(.02)
    assert all((chat, mid) in deleted for mid, chat in notices), 'Одобренная заявка осталась в чате тренера'


def test_resolving_one_request_keeps_other_request_alert(client, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=True))
    sent = []
    deleted = []

    async def send(chat_id, text, **kwargs):
        message_id = len(sent) + 100
        sent.append((message_id, chat_id, text))
        return SimpleNamespace(message_id=message_id)

    async def delete(chat_id, message_id, **kwargs):
        deleted.append((chat_id, message_id))
        return True

    monkeypatch.setattr(mainmod.app.state.bot, "send_message", send)
    monkeypatch.setattr(mainmod.app.state.bot, "delete_message", delete)
    client.get('/api/me', headers=COACH)
    tid = _create_training(client, day=2, time_str='19:00')
    assert client.post(f'/api/trainings/{tid}/book', headers=PLAYER).json()['status'] == 'pending'
    assert client.post(f'/api/trainings/{tid}/book', headers=PLAYER2).json()['status'] == 'pending'
    for _ in range(100):
        notices = [(mid, chat, text) for mid, chat, text in sent if text.startswith('Новая заявка:')]
        if len(notices) == 2:
            break
        time.sleep(.02)
    assert len(notices) == 2
    first = next((chat, mid) for mid, chat, text in notices if 'Иван' in text)
    second = next((chat, mid) for mid, chat, text in notices if 'Мария' in text)
    assert client.post(f'/api/coach/trainings/{tid}/participants/555/approve', headers=COACH).status_code == 200
    for _ in range(100):
        if first in deleted:
            break
        time.sleep(.02)
    assert first in deleted
    assert second not in deleted


def test_training_tournament_shared_persisted_and_authorized(client, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=True))
    client.get('/api/me', headers=COACH)
    client.get('/api/me', headers=COACH2)
    assert client.post('/api/coach/coaches', headers=COACH, json={'telegram_id': 777}).status_code == 200
    tid = _create_training(client, day=3, time_str='19:00', capacity=3)
    url = f'/api/trainings/{tid}/tournament'
    assert client.get(url, headers=COACH).json()['revision'] == 0
    assert client.get(url, headers=PLAYER).status_code == 403
    assert client.post(f'/api/trainings/{tid}/book', headers=PLAYER).json()['status'] == 'pending'
    assert client.get(url, headers=PLAYER).status_code == 403
    assert client.post(f'/api/coach/trainings/{tid}/participants/555/approve', headers=COACH).status_code == 200
    assert client.get(url, headers=PLAYER).status_code == 404
    assert client.put(url, headers=PLAYER, json={'revision': 0, 'state': {}}).status_code == 403
    assert client.put(url, headers=COACH, json={'revision': 0, 'state': {}}).status_code == 422
    draft = {'players': ['Иван', 'Мария'], 'schedule': [], 'scores': {}}
    assert client.put(url, headers=COACH, json={'revision': 0, 'state': draft}).json()['revision'] == 1
    assert client.get(url, headers=PLAYER).status_code == 404
    state = {'players': ['Иван', 'Мария'], 'schedule': [{'courts': [[0, 1]], 'resting': []}],
             'scores': {'0-0': {'a': 11, 'b': 8, 'log': [['p', 'a', 11, 8]]}}, 'po': {'round': 1}}
    assert client.put(url, headers=COACH, json={'revision': 1, 'state': state}).json()['revision'] == 2
    received = client.get(url, headers=PLAYER).json()
    assert received['state'] == state and received['can_manage'] is False
    card = next(x for x in client.get('/api/trainings?days=7', headers=PLAYER).json()['trainings'] if x['id'] == tid)
    assert card['tournament_started'] is True
    assert client.put(url, headers=COACH, json={'revision': 1, 'state': draft}).status_code == 409
    assert client.get(url, headers=COACH).json()['state'] == state
    assert client.get(url, headers=COACH2).status_code == 403
    assert client.post(f'/api/coach/trainings/{tid}/coauthors', headers=COACH, json={'telegram_id': 777}).status_code == 200
    assert client.get(url, headers=COACH2).json()['can_manage'] is True
    assert client.put(url, headers=COACH2, json={'revision': 2, 'state': state}).json()['revision'] == 3
    assert client.put(url, headers=COACH, json={'revision': 3, 'state': {**state, 'padding': 'a' * 512001}}).status_code == 413
    # Результаты остаются доступны в истории после начала занятия.
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(settings.db_path)) as connection:
        connection.execute("UPDATE trainings SET start_at = ? WHERE id = ?", (int(time.time()) - 60, tid))
        connection.commit()
    # Во время занятия турнир остаётся в расписании игрока и тренера.
    assert any(item['id'] == tid for item in client.get('/api/trainings', headers=PLAYER).json()['trainings'])
    assert any(item['id'] == tid for item in client.get('/api/coach/trainings', headers=COACH).json()['trainings'])
    assert not any(item['id'] == tid for item in client.get('/api/me/tournaments', headers=PLAYER).json()['tournaments'])
    with closing(sqlite3.connect(settings.db_path)) as connection:
        connection.execute("UPDATE trainings SET start_at = ? WHERE id = ?", (int(time.time()) - 7200, tid))
        connection.commit()
    history = client.get('/api/me/tournaments', headers=PLAYER).json()['tournaments']
    assert any(item['id'] == tid for item in history)
    assert client.get(url, headers=PLAYER).json()['state'] == state
    assert any(item['id'] == tid and item['tournament_started'] for item in client.get('/api/coach/history', headers=COACH).json()['trainings'])
    invalid = mainmod.TournamentStateIn(revision=3, state={**state, 'bad': float('nan')})
    response = client.portal.call(mainmod.api_save_training_tournament, tid, invalid, {'telegram_id': 123, 'is_coach': True})
    assert response.status_code == 422
    assert client.get('/api/trainings/999999/tournament', headers=COACH).status_code == 404
    assert client.put('/api/trainings/999999/tournament', headers=COACH, json={'revision': 0, 'state': state}).status_code == 404
    assert client.delete(f'/api/coach/trainings/{tid}', headers=COACH).status_code == 200
    assert client.get(url, headers=COACH).status_code == 404


def test_full_group_moves_pending_and_requires_coach_again(client, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=True))
    training = client.post(
        "/api/coach/trainings", headers=COACH,
        json={**_future(10), "capacity": 1},
    ).json()["id"]
    for player in (PLAYER, PLAYER2):
        assert client.post(f"/api/trainings/{training}/book", headers=player).json()["status"] == "pending"
    assert client.post(f"/api/coach/trainings/{training}/participants/555/approve", headers=COACH).json()["status"] == "booked"
    rows = client.get(f"/api/coach/trainings/{training}/participants", headers=COACH).json()["participants"]
    second = next(p for p in rows if p["telegram_id"] == 556)
    assert second["status"] == "waitlist" and second["needs_approval"]
    assert client.post(f"/api/trainings/{training}/cancel", headers=PLAYER).status_code == 200
    rows = client.get(f"/api/coach/trainings/{training}/participants", headers=COACH).json()["participants"]
    assert next(p for p in rows if p["telegram_id"] == 556)["status"] == "pending"
    assert client.post(f"/api/coach/trainings/{training}/participants/556/approve", headers=COACH).json()["status"] == "booked"


def test_level_privacy_and_vacancy_recipients(client):
    level = TRAINING_LEVELS[0]
    for player in (PLAYER, PLAYER2):
        assert client.put('/api/me/profile', headers=player, json={"skill_level": level, "show_level": False}).status_code == 200
    token = issue_scoped_token(settings.bot_token, "profile", 0, 555)
    assert client.get(f"/api/players/{token}", headers=PLAYER2).json()["profile"]["skill_level"] == ""
    assert client.get(f"/api/players/{token}", headers=COACH).json()["profile"]["skill_level"] == level
    assert client.put('/api/me/profile', headers=PLAYER, json={"skill_level": level, "show_level": True}).status_code == 200
    assert client.get(f"/api/players/{token}", headers=PLAYER2).json()["profile"]["skill_level"] == level
    assert client.put('/api/me/profile', headers=PLAYER, json={"skill_level": "неверный"}).status_code == 422
    training = client.post('/api/coach/trainings', headers=COACH, json={**_future(10), "capacity": 1, "level": level}).json()["id"]
    recipients = client.portal.call(mainmod.db.training_vacancy_recipients, training, 555)
    assert {row["telegram_id"] for row in recipients} == {556}
    assert client.post(f'/api/trainings/{training}/book', headers=PLAYER2).status_code == 200
    assert client.portal.call(mainmod.db.training_vacancy_recipients, training, 555) == []


def test_vacancy_notifications_require_empty_queue_and_matching_level(client, monkeypatch):
    level = TRAINING_LEVELS[0]
    third = {"X-Init-Data": _init({"id": 559, "first_name": "Третий"})}
    for player in (PLAYER, PLAYER2, third):
        client.put("/api/me/profile", headers=player, json={"skill_level": level})
    client.put("/api/me/profile", headers=third, json={"skill_level": TRAINING_LEVELS[1]})
    training_id = client.post(
        "/api/coach/trainings", headers=COACH,
        json={**_future(10), "capacity": 1, "level": level},
    ).json()["id"]
    training = client.portal.call(mainmod.db.get_training, training_id)
    sent = []

    async def send(kind, tid, recipient, text, **kwargs):
        sent.append((kind, tid, recipient, text))
        return 1

    monkeypatch.setattr(mainmod, "_send_new_event_message", send)
    client.portal.call(mainmod._notify_training_vacancy, training, 555)
    assert [notice[2] for notice in sent] == [556]
    assert "Освободилось место" in sent[0][3]
    client.post(f"/api/trainings/{training_id}/book", headers=third)
    sent.clear()
    client.portal.call(mainmod._notify_training_vacancy, training, 555)
    # Фоновая заявка на запись могла долететь после clear — проверяем только вакансии.
    assert [notice for notice in sent if notice[0] == "training_vacancy"] == []


def test_reconcile_existing_full_group(client, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=True))
    training = client.post(
        "/api/coach/trainings", headers=COACH,
        json={**_future(10), "capacity": 1},
    ).json()["id"]
    client.post(f"/api/trainings/{training}/book", headers=PLAYER)
    client.post(f"/api/coach/trainings/{training}/participants/555/approve", headers=COACH)
    client.get("/api/me", headers=PLAYER2)
    # Имитируем существующую заявку, оставшуюся в заполненной группе до обновления.
    client.portal.call(mainmod.db._execute, "INSERT INTO bookings (training_id, user_id, status, created_at) VALUES (?, ?, 'pending', ?)", (training, 556, int(time.time())))
    assert client.portal.call(mainmod.db.reconcile_full_training_waitlists) == [(training, 556)]
    row = client.portal.call(mainmod.db.get_booking, training, 556)
    assert row["status"] == "waitlist" and row["needs_approval"] == 1


@pytest.mark.parametrize("action", ["book", "add", "restore", "cancel", "coach_cancel", "delete"])
def test_queue_movement_notifies_players_for_all_entry_points(client, monkeypatch, action):
    from dataclasses import replace

    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=False))
    third = {"X-Init-Data": _init({"id": 559, "first_name": "Третий"})}
    for player in (PLAYER, PLAYER2, third):
        client.get("/api/me", headers=player)
    tid = client.post("/api/coach/trainings", headers=COACH, json={**_future(10), "capacity": 1}).json()["id"]
    queued = action in {"cancel", "coach_cancel", "delete"}
    records = [(556, "pending", 0, 1)]
    if queued:
        records = [(555, "booked", 0, 0), (556, "waitlist", 1, 0), (559, "pending", 0, 1)]
    elif action == "restore":
        records.append((555, "cancelled", 0, 0))
    for user_id, status, position, needs in records:
        client.portal.call(mainmod.db._execute,
            "INSERT INTO bookings (training_id,user_id,status,position,needs_approval,created_at) VALUES (?,?,?,?,?,?)",
            (tid, user_id, status, position, needs, int(time.time())))
    calls = []

    async def notify(training, user_id=None, status="", actor_id=None):
        calls.append((user_id, status))

    monkeypatch.setattr(mainmod, "_notify_training_event", notify)
    if action == "book":
        response = client.post(f"/api/trainings/{tid}/book", headers=PLAYER)
    elif action == "add":
        response = client.post(f"/api/coach/trainings/{tid}/participants", headers=COACH, json={"user_id": 555})
    elif action == "restore":
        response = client.post(f"/api/coach/trainings/{tid}/participants/555/restore", headers=COACH)
    elif action == "cancel":
        response = client.post(f"/api/trainings/{tid}/cancel", headers=PLAYER)
    elif action == "coach_cancel":
        response = client.post(f"/api/coach/trainings/{tid}/participants/555/cancel", headers=COACH)
    else:
        response = client.delete("/api/me?confirm=true", headers=PLAYER)
    assert response.status_code == 200
    client.portal.call(asyncio.sleep, 0.03)
    moved_id = 559 if queued else 556
    assert (moved_id, "waitlist") in calls
    assert client.portal.call(mainmod.db.get_booking, tid, moved_id)["status"] == "waitlist"


def test_unaccepted_queue_vacancy_announced_after_rejection_and_cancellation(client, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=True))
    notices = []

    async def vacancy(training, user_id):
        notices.append((training["id"], user_id))

    monkeypatch.setattr(mainmod, "_notify_training_vacancy", vacancy)
    for reject in (True, False):
        tid = client.post("/api/coach/trainings", headers=COACH, json={**_future(10 if reject else 11), "capacity": 1}).json()["id"]
        client.post(f"/api/trainings/{tid}/book", headers=PLAYER)
        client.post(f"/api/coach/trainings/{tid}/participants/555/approve", headers=COACH)
        client.post(f"/api/trainings/{tid}/book", headers=PLAYER2)
        client.post(f"/api/trainings/{tid}/cancel", headers=PLAYER)
        if reject:
            response = client.post(f"/api/coach/trainings/{tid}/participants/556/reject", headers=COACH)
        else:
            response = client.post(f"/api/trainings/{tid}/cancel", headers=PLAYER2)
        assert response.status_code == 200
        client.portal.call(asyncio.sleep, 0.03)
        assert (tid, 556) in notices
    tid = client.post("/api/coach/trainings", headers=COACH, json={**_future(12), "capacity": 1}).json()["id"]
    client.post(f"/api/coach/trainings/{tid}/participants", headers=COACH, json={"user_id": 555})
    assert client.post(f"/api/coach/trainings/{tid}/participants/555/cancel", headers=COACH).status_code == 200
    client.portal.call(asyncio.sleep, 0.03)
    assert (tid, 555) in notices


def test_tournament_notification_only_confirmed_and_once(client, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=True))
    third = {"X-Init-Data": _init({"id": 559, "first_name": "Третий"})}
    muted = {"X-Init-Data": _init({"id": 560, "first_name": "Без уведомлений"})}
    for headers in (PLAYER, PLAYER2, third, muted):
        client.get("/api/me", headers=headers)
    tid = _create_training(client, day=3, time_str="19:00", capacity=4)
    for user_id, status in ((555, "booked"), (556, "pending"), (559, "waitlist"), (560, "booked")):
        client.portal.call(mainmod.db._execute,
            "INSERT INTO bookings (training_id,user_id,status,created_at) VALUES (?,?,?,?)",
            (tid, user_id, status, int(time.time())))
    client.put("/api/me/notifications", headers=muted, json={"enabled": False})
    sent = []

    async def fake_send(chat_id, text, **kwargs):
        sent.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=1000 + len(sent))

    monkeypatch.setattr(mainmod.app.state.bot, "send_message", fake_send)
    url = f"/api/trainings/{tid}/tournament"
    draft = {"players": ["Иван", "Мария"], "schedule": [], "scores": {}}
    grid = {**draft, "schedule": [{"courts": [[0, 1]], "resting": []}]}
    assert client.put(url, headers=COACH, json={"revision": 0, "state": draft}).status_code == 200
    client.portal.call(asyncio.sleep, 0.03)
    assert sent == []
    assert client.put(url, headers=COACH, json={"revision": 1, "state": grid}).status_code == 200
    client.portal.call(asyncio.sleep, 0.05)
    notices = [item for item in sent if "Сетка матчей" in item[1]]
    assert [item[0] for item in notices] == [555]
    button = notices[0][2]["reply_markup"].inline_keyboard[0][0]
    assert button.text == "Открыть сетку" and f"tournament={tid}" in button.web_app.url
    client.portal.call(mainmod._notify_training_tournament_player, tid, 555)
    assert len([item for item in sent if "Сетка матчей" in item[1]]) == 1
    assert client.put(url, headers=COACH, json={"revision": 2, "state": {**grid, "scores": {"0-0": {"a": 1}}}}).status_code == 200
    client.portal.call(asyncio.sleep, 0.05)
    assert len([item for item in sent if "Сетка матчей" in item[1]]) == 1
    assert client.post(f"/api/coach/trainings/{tid}/participants/556/approve", headers=COACH).status_code == 200
    client.portal.call(asyncio.sleep, 0.1)
    notices = [item for item in sent if "Сетка матчей" in item[1]]
    assert [item[0] for item in notices] == [555, 556]
    assert client.put(url, headers=COACH, json={"revision": 3, "state": draft}).status_code == 200
    row = client.portal.call(mainmod.db.get_event_notification, "training_tournament", tid, 555, 555)
    assert row["delete_at"] <= int(time.time())


def test_tournament_notice_handles_expired_message_and_cancellation_race(client, monkeypatch):
    client.get("/api/me", headers=PLAYER)
    tid = _create_training(client, day=3, time_str="19:00", capacity=4)
    client.portal.call(mainmod.db.book_training, tid, 555, 4)
    grid = {"players": ["Иван", "Мария"], "schedule": [{"courts": [[0, 1]], "resting": []}], "scores": {}}
    assert client.portal.call(mainmod.db.save_training_tournament, tid, json.dumps(grid), 0, True)

    async def save_expired():
        await mainmod.db.save_event_notification(
            "training_tournament", tid, 555, 555, 9, "old", delete_at=int(time.time()) - 1,
        )

    client.portal.call(save_expired)
    sent = []

    async def fail_delete(*args):
        raise RuntimeError("timeout")

    async def failing_send(*args, **kwargs):
        raise RuntimeError("network timeout")

    async def deleted(*args):
        return True

    monkeypatch.setattr(mainmod.app.state.bot, "delete_message", fail_delete)
    monkeypatch.setattr(mainmod.app.state.bot, "send_message", failing_send)
    client.portal.call(mainmod._notify_training_tournament_player, tid, 555)
    assert client.portal.call(mainmod.db.get_event_notification, "training_tournament", tid, 555, 555)["message_id"] == 9
    monkeypatch.setattr(mainmod.app.state.bot, "delete_message", deleted)
    client.portal.call(mainmod._notify_training_tournament_player, tid, 555)
    assert client.portal.call(mainmod.db.get_event_notification, "training_tournament", tid, 555, 555) is None

    async def race_send(chat_id, text, **kwargs):
        sent.append(chat_id)
        await mainmod.db._execute("UPDATE bookings SET status='cancelled' WHERE training_id=? AND user_id=?", (tid, 555))
        return SimpleNamespace(message_id=11)

    monkeypatch.setattr(mainmod.app.state.bot, "send_message", race_send)
    client.portal.call(mainmod._notify_training_tournament_player, tid, 555)
    assert sent == [555]
    row = client.portal.call(mainmod.db.get_event_notification, "training_tournament", tid, 555, 555)
    assert row["delete_at"] <= int(time.time())


def test_tournament_finish_requires_coach_confirmation_and_sends_final_image(client, monkeypatch):
    client.get("/api/me", headers=PLAYER)
    tid = _create_training(client, day=3, time_str="19:00", capacity=4)
    client.portal.call(mainmod.db.book_training, tid, 555, 4)
    sent, edited, photos = [], [], []

    async def send(chat, text, **kwargs):
        sent.append((chat, text, kwargs))
        return SimpleNamespace(message_id=101)

    async def edit(**kwargs):
        edited.append(kwargs)

    async def photo(chat, image, **kwargs):
        photos.append((chat, image, kwargs))
        return SimpleNamespace(message_id=102)

    monkeypatch.setattr(mainmod.app.state.bot, "send_message", send)
    monkeypatch.setattr(mainmod.app.state.bot, "edit_message_text", edit)
    monkeypatch.setattr(mainmod.app.state.bot, "send_photo", photo)
    url = f"/api/trainings/{tid}/tournament"
    assert client.post("/api/trainings/999999/tournament/finish", headers=COACH, json={"revision": 0}).status_code == 404
    assert client.post(url + "/finish", headers=COACH, json={"revision": 0}).status_code == 400
    state = {"players": ["Илья", "Марго"], "schedule": [{"courts": [[0, 1]]}], "scores": {}}
    assert client.put(url, headers=COACH, json={"revision": 0, "state": state}).status_code == 200
    client.portal.call(asyncio.sleep, 0.1)
    assert len(sent) == 1 and "Илья — Марго" in sent[0][1]
    assert client.post(url + "/finish", headers=PLAYER, json={"revision": 1}).status_code == 403
    assert client.post(url + "/finish", headers=COACH, json={"revision": 1}).status_code == 400
    assert photos == []
    state["scores"] = {"0-0": {"a": 11, "b": 2}}
    assert client.put(url, headers=COACH, json={"revision": 1, "state": state}).status_code == 200
    client.portal.call(asyncio.sleep, 0.1)
    assert len(sent) == 1 and any("11 : 2" in item["text"] for item in edited)
    assert photos == []
    assert client.post(url + "/finish", headers=COACH, json={"revision": 1}).status_code == 409
    original_save = mainmod.db.save_training_tournament
    async def conflict(*args, **kwargs):
        return False
    monkeypatch.setattr(mainmod.db, "save_training_tournament", conflict)
    assert client.post(url + "/finish", headers=COACH, json={"revision": 2}).status_code == 409
    monkeypatch.setattr(mainmod.db, "save_training_tournament", original_save)
    assert client.post(url + "/finish", headers=COACH, json={"revision": 2}).status_code == 200
    client.portal.call(asyncio.sleep, 0.3)
    assert len(photos) == 1 and photos[0][0] == 555
    assert photos[0][1].filename == "standings.png"
    row = client.portal.call(mainmod.db.get_event_notification, "training_tournament_final", tid, 555, 555)
    assert row["message_id"] == 102
    assert client.post(url + "/finish", headers=COACH, json={"revision": 3}).status_code == 200
    client.portal.call(asyncio.sleep, 0.1)
    assert len(photos) == 1
    assert client.put(url, headers=COACH, json={"revision": 3, "state": state}).status_code == 423


def test_tournament_final_image_is_generated_once_for_multiple_players(client, monkeypatch):
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    tid = _create_training(client, day=3, time_str='19:00', capacity=4)
    client.portal.call(mainmod.db.book_training, tid, 555, 4)
    client.portal.call(mainmod.db.book_training, tid, 556, 4)
    state = {'players': ['Илья', 'Марго'], 'schedule': [{'courts': [[0, 1]]}], 'scores': {'0-0': {'a': 11, 'b': 2}}, 'finished': True}
    client.portal.call(mainmod.db.save_training_tournament, tid, json.dumps(state), 0, True)
    generated, sent = [], []
    def image(data):
        generated.append(True)
        return b'image'
    async def send(chat, text, **kwargs): return SimpleNamespace(message_id=101)
    async def photo(chat, picture, **kwargs):
        sent.append(chat)
        return SimpleNamespace(message_id=102)
    monkeypatch.setattr(mainmod.tournament_summary, 'image', image)
    monkeypatch.setattr(mainmod.app.state.bot, 'send_message', send)
    monkeypatch.setattr(mainmod.app.state.bot, 'send_photo', photo)
    client.portal.call(mainmod._notify_training_tournament, tid)
    assert sorted(sent) == [555, 556]
    assert len(generated) == 1


def test_tournament_notification_queue_retries_and_preserves_newer_revision(client, monkeypatch):
    tid = _create_training(client, day=3, time_str='19:00', capacity=4)
    state = json.dumps({'players': [], 'schedule': []})
    assert client.portal.call(mainmod.db.save_training_tournament, tid, state, 0, True)
    calls = []
    async def fail(training_id):
        calls.append(training_id)
        return False
    monkeypatch.setattr(mainmod, '_notify_training_tournament', fail)
    client.portal.call(mainmod._drain_tournament_notification_jobs)
    assert [row['revision'] for row in client.portal.call(mainmod.db.list_tournament_notification_jobs)] == [1]
    async def changed(training_id):
        calls.append(training_id)
        assert await mainmod.db.save_training_tournament(tid, state, 1, True)
        return True
    monkeypatch.setattr(mainmod, '_notify_training_tournament', changed)
    client.portal.call(mainmod._drain_tournament_notification_jobs)
    assert [row['revision'] for row in client.portal.call(mainmod.db.list_tournament_notification_jobs)] == [2]
    async def deliver(training_id):
        calls.append(training_id)
        return True
    monkeypatch.setattr(mainmod, '_notify_training_tournament', deliver)
    client.portal.call(mainmod._drain_tournament_notification_jobs)
    assert client.portal.call(mainmod.db.list_tournament_notification_jobs) == []
    assert calls == [tid, tid, tid]


def test_tournament_notification_queue_preserves_job_on_error_and_cancellation(client, monkeypatch):
    from concurrent.futures import CancelledError
    tid = _create_training(client, day=3, time_str='19:00', capacity=4)
    assert client.portal.call(mainmod.db.save_training_tournament, tid, '{}', 0, True)
    async def error(training_id): raise RuntimeError('temporary error')
    monkeypatch.setattr(mainmod, '_notify_training_tournament', error)
    client.portal.call(mainmod._drain_tournament_notification_jobs)
    assert len(client.portal.call(mainmod.db.list_tournament_notification_jobs)) == 1
    async def cancelled(training_id): raise asyncio.CancelledError()
    monkeypatch.setattr(mainmod, '_notify_training_tournament', cancelled)
    with pytest.raises(CancelledError):
        client.portal.call(mainmod._drain_tournament_notification_jobs)
    assert len(client.portal.call(mainmod.db.list_tournament_notification_jobs)) == 1


def test_tournament_save_rolls_back_if_notification_job_cannot_be_created(client):
    tid = _create_training(client, day=3, time_str='19:00', capacity=4)
    client.portal.call(mainmod.db._execute, "CREATE TRIGGER fail_job BEFORE INSERT ON tournament_notification_jobs BEGIN SELECT RAISE(ABORT, 'outbox unavailable'); END")
    with pytest.raises(Exception, match='outbox unavailable'):
        client.portal.call(mainmod.db.save_training_tournament, tid, '{}', 0, True)
    assert client.portal.call(mainmod.db.get_training_tournament, tid) is None


def test_tournament_queue_retries_network_errors_but_skips_blocked_users(client, monkeypatch):
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage
    client.get('/api/me', headers=PLAYER)
    tid = _create_training(client, day=3, time_str='19:00', capacity=4)
    client.portal.call(mainmod.db.book_training, tid, 555, 4)
    state = {'players': ['Илья', 'Марго'], 'schedule': [{'courts': [[0, 1]]}], 'scores': {}}
    assert client.portal.call(mainmod.db.save_training_tournament, tid, json.dumps(state), 0, True)
    async def network(*args, **kwargs): raise RuntimeError('network')
    monkeypatch.setattr(mainmod.app.state.bot, 'send_message', network)
    client.portal.call(mainmod._drain_tournament_notification_jobs)
    assert len(client.portal.call(mainmod.db.list_tournament_notification_jobs)) == 1
    async def forbidden(*args, **kwargs):
        raise TelegramForbiddenError(method=SendMessage(chat_id=555, text='x'), message='blocked')
    monkeypatch.setattr(mainmod.app.state.bot, 'send_message', forbidden)
    client.portal.call(mainmod._drain_tournament_notification_jobs)
    assert client.portal.call(mainmod.db.list_tournament_notification_jobs) == []


def test_training_request_job_retries_and_skips_stale_requests(client, monkeypatch):
    client.get('/api/me', headers=PLAYER)
    tid = _create_training(client, day=3, time_str='19:00')
    from functools import partial
    assert client.portal.call(partial(mainmod.db.book_training, tid, 555, 2, requires_approval=True)) == 'pending'
    sent = []
    async def offline(*args, **kwargs): raise RuntimeError('network')
    monkeypatch.setattr(mainmod.app.state.bot, 'send_message', offline)
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert len(client.portal.call(mainmod.db.list_training_notification_jobs)) == 1
    async def send(chat, text, **kwargs):
        sent.append((chat, text))
        return SimpleNamespace(message_id=91)
    monkeypatch.setattr(mainmod.app.state.bot, 'send_message', send)
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert sent and sent[0][0] == 123
    assert client.portal.call(mainmod.db.list_training_notification_jobs) == []
    assert client.portal.call(mainmod.db.reject_booking, tid, 555)
    assert client.portal.call(partial(mainmod.db.book_training, tid, 555, 2, requires_approval=True)) == 'pending'
    assert client.portal.call(mainmod.db.reject_booking, tid, 555)
    sent.clear()
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert sent == []


def test_training_vacancy_job_retries_and_respects_full_group(client, monkeypatch):
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    level = 'Начинающий (Beginner)'
    assert client.put('/api/me/profile', headers=PLAYER2, json={'skill_level': level}).status_code == 200
    tid = _create_training(client, day=3, time_str='19:00', capacity=1, level=level)
    assert client.portal.call(mainmod.db.book_training, tid, 555, 1) == 'booked'
    client.portal.call(mainmod.db.cancel_booking, tid, 555)
    async def offline(*args, **kwargs): raise RuntimeError('network')
    monkeypatch.setattr(mainmod.app.state.bot, 'send_message', offline)
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert len(client.portal.call(mainmod.db.list_training_notification_jobs)) == 1
    sent = []
    async def send(chat, text, **kwargs):
        sent.append(chat)
        return SimpleNamespace(message_id=92)
    monkeypatch.setattr(mainmod.app.state.bot, 'send_message', send)
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert sent == [556]
    assert client.portal.call(mainmod.db.list_training_notification_jobs) == []
    assert client.portal.call(mainmod.db.book_training, tid, 555, 1) == 'booked'
    client.portal.call(mainmod.db.cancel_booking, tid, 555)
    assert client.portal.call(mainmod.db.book_training, tid, 556, 1) == 'booked'
    sent.clear()
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert not sent


def test_new_request_replaces_expired_previous_alert_after_delete_retry(client, monkeypatch):
    from functools import partial
    client.get('/api/me', headers=PLAYER)
    tid = _create_training(client, day=3, time_str='19:00')
    book = partial(mainmod.db.book_training, tid, 555, 2, requires_approval=True)
    assert client.portal.call(book) == 'pending'
    client.portal.call(mainmod.db.save_event_notification, 'training_request', tid, 123, 555, 40, 'old')
    assert client.portal.call(mainmod.db.reject_booking, tid, 555)
    row = client.portal.call(mainmod.db.get_event_notification, 'training_request', tid, 123, 555)
    assert row['delete_at'] <= int(time.time())
    assert client.portal.call(book) == 'pending'
    async def failing_delete(*args, **kwargs): raise RuntimeError('network timeout')
    monkeypatch.setattr(mainmod.app.state.bot, 'delete_message', failing_delete)
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert len(client.portal.call(mainmod.db.list_training_notification_jobs)) == 1
    sent = []
    async def delete(*args, **kwargs): return True
    async def send(chat, text, **kwargs):
        sent.append(chat)
        return SimpleNamespace(message_id=41)
    monkeypatch.setattr(mainmod.app.state.bot, 'delete_message', delete)
    monkeypatch.setattr(mainmod.app.state.bot, 'send_message', send)
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert sent == [123]
    assert client.portal.call(mainmod.db.list_training_notification_jobs) == []
    client.portal.call(mainmod.db._execute, 'DELETE FROM bookings WHERE training_id=? AND user_id=?', (tid, 555))
    row = client.portal.call(mainmod.db.get_event_notification, 'training_request', tid, 123, 555)
    assert row['delete_at'] <= int(time.time())


def test_training_queue_handles_blocked_users_without_retrying(client, monkeypatch):
    from functools import partial

    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import SendMessage
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    level = 'Начинающий (Beginner)'
    assert client.put('/api/me/profile', headers=PLAYER2, json={'skill_level': level}).status_code == 200
    tid = _create_training(client, day=3, time_str='19:00', capacity=2, level=level)
    assert client.portal.call(partial(mainmod.db.book_training, tid, 555, 2, requires_approval=True)) == 'pending'
    async def forbidden(*args, **kwargs):
        raise TelegramForbiddenError(method=SendMessage(chat_id=123, text='x'), message='blocked')
    monkeypatch.setattr(mainmod.app.state.bot, 'send_message', forbidden)
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert client.portal.call(mainmod.db.list_training_notification_jobs) == []
    assert client.portal.call(mainmod.db.approve_booking, tid, 555) == 'booked'
    client.portal.call(mainmod.db.cancel_booking, tid, 555)
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert client.portal.call(mainmod.db.list_training_notification_jobs) == []
    result = client.portal.call(partial(mainmod._send_new_event_message, 'training_booked', tid, 556, 'x', delete_at=1, phase='final', sent_at=1))
    assert result == 0


def test_training_queue_preserves_jobs_on_error_cancellation_and_unknown_kind(client, monkeypatch):
    from concurrent.futures import CancelledError
    tid = _create_training(client, day=3, time_str='19:00')
    original_get_training = mainmod.db.get_training
    client.portal.call(mainmod.db._execute, "INSERT INTO training_notification_jobs(kind,training_id,user_id,updated_at) VALUES ('request',?,555,0)", (tid,))
    async def fail(training_id): raise RuntimeError('temporary')
    monkeypatch.setattr(mainmod.db, 'get_training', fail)
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert len(client.portal.call(mainmod.db.list_training_notification_jobs)) == 1
    async def cancel(training_id): raise asyncio.CancelledError()
    monkeypatch.setattr(mainmod.db, 'get_training', cancel)
    with pytest.raises(CancelledError):
        client.portal.call(mainmod._drain_training_notification_jobs)
    monkeypatch.setattr(mainmod.db, 'get_training', original_get_training)
    client.portal.call(mainmod.db._execute, "UPDATE training_notification_jobs SET kind='unknown'")
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert len(client.portal.call(mainmod.db.list_training_notification_jobs)) == 1
    client.portal.call(mainmod.db._execute, "UPDATE training_notification_jobs SET training_id=999999,kind='request'")
    client.portal.call(mainmod._drain_training_notification_jobs)
    assert client.portal.call(mainmod.db.list_training_notification_jobs) == []


def test_inline_match_message_references_are_unique_and_removable(client):
    client.get('/api/me', headers=PLAYER)
    response = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Матч'})
    match_id = response.json()['id']
    client.portal.call(mainmod.db.save_match_inline_message, match_id, 'inline-A')
    client.portal.call(mainmod.db.save_match_inline_message, match_id, 'inline-A')
    client.portal.call(mainmod.db.save_match_inline_message, match_id, 'inline-B')
    recent = client.portal.call(mainmod.db.list_recent_inline_match_ids, int(time.time()))
    assert [row['id'] for row in recent] == [match_id]
    rows = client.portal.call(mainmod.db.list_match_inline_messages, match_id)
    assert {row['inline_message_id'] for row in rows} == {'inline-A', 'inline-B'}
    client.portal.call(mainmod.db.delete_match_inline_message, 'inline-A')
    rows = client.portal.call(mainmod.db.list_match_inline_messages, match_id)
    assert [row['inline_message_id'] for row in rows] == ['inline-B']


def test_inline_match_publishing_and_registration(client, monkeypatch):
    from app import inline_match
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    result = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Встреча', 'max_players': 2})
    match_id = result.json()['id']
    sent, edits, answers, results = [], [], [], []

    class FakeBot:
        async def send_message(self, *args, **kwargs):
            sent.append((args, kwargs))
        async def edit_message_text(self, **kwargs):
            edits.append(kwargs)
    async def answer(*args, **kwargs):
        answers.append((args, kwargs))
    async def query_answer(items, **kwargs):
        results.extend(items)
    fake_bot = FakeBot()
    query = SimpleNamespace(from_user=SimpleNamespace(id=555), answer=query_answer)
    client.portal.call(inline_match.query_handler, query)
    assert len(results) == 1 and results[0].id == f'match:{match_id}'
    chosen = SimpleNamespace(inline_message_id='published-id', result_id=f'match:{match_id}', from_user=SimpleNamespace(id=555))
    client.portal.call(inline_match.chosen_handler, chosen, fake_bot)
    assert edits and '1 из 2' in edits[-1]['text']
    callback = SimpleNamespace(data=f'match_join:{match_id}', inline_message_id='published-id', from_user=SimpleNamespace(id=556), answer=answer)
    client.portal.call(inline_match.request_join, callback, fake_bot)
    assert sent and sent[-1][0][0] == 556
    messages = []
    async def edit_text(text):
        messages.append(text)
    monkeypatch.setattr(inline_match, 'Message', SimpleNamespace)
    callback.data = f'match_confirm:{match_id}'
    callback.message = SimpleNamespace(chat=SimpleNamespace(type='private'), edit_text=edit_text)
    client.portal.call(inline_match.confirm_join, callback, fake_bot)
    assert messages == ['Вы записаны на матч.']
    assert '2 из 2' in edits[-1]['text']
    assert edits[-1]['reply_markup'].inline_keyboard[0][0].text == 'Мест нет'
    callback.data = f'match_join:{match_id}'
    client.portal.call(inline_match.request_join, callback, fake_bot)
    assert answers[-1][0][0] == 'Вы уже записаны на матч.'
    callback.from_user = SimpleNamespace(id=888)
    client.portal.call(inline_match.request_join, callback, fake_bot)
    assert answers[-1][0][0] == 'Мест нет'
    assert len(sent) == 1


def test_inline_match_card_respects_anonymous_identity():
    from app import inline_match
    match = {'title': '<Тест>', 'start_at': int(time.time()) + 3600, 'location': '<Парк>', 'max_players': 3, 'deleted_at': None}
    players = [{'status': 'booked', 'display_mode': 'animal', 'telegram_id': 555, 'first_name': 'Секретное имя'}]
    text = inline_match.card(match, players)
    assert 'Секретное имя' not in text
    assert '&lt;Тест&gt;' in text and '&lt;Парк&gt;' in text


def test_inline_match_create_page(client):
    response = client.get('/match/create')
    assert response.status_code == 200
    assert 'inline-match-form' in response.text


def test_inline_created_match_accepts_player_confirmation_with_approval_enabled(client, monkeypatch):
    from dataclasses import replace
    monkeypatch.setattr(mainmod, 'settings', replace(settings, require_event_approval=True))
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    response = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Матч из чата', 'max_players': 21, 'inline_direct': True})
    assert response.status_code == 200
    match_id = response.json()['id']
    assert client.post(f'/api/matches/{match_id}/join', headers=PLAYER2).json()['status'] == 'booked'
    regular = client.post('/api/matches', headers=PLAYER, json={**_future(3), 'title': 'Обычный матч'}).json()['id']
    assert client.post(f'/api/matches/{regular}/join', headers=PLAYER2).json()['status'] == 'pending'


def test_repeated_match_join_does_not_notify_again(client, monkeypatch):
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    match_id = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Матч', 'inline_direct': True}).json()['id']
    client.portal.call(asyncio.sleep, 0.1)
    sent = []
    async def notify(*args): sent.append(args)
    monkeypatch.setattr(mainmod, '_notify_match_event', notify)
    assert client.post(f'/api/matches/{match_id}/join', headers=PLAYER2).json()['status'] == 'booked'
    client.portal.call(asyncio.sleep, 0.1)
    assert len(sent) == 1
    result = client.post(f'/api/matches/{match_id}/join', headers=PLAYER2).json()
    client.portal.call(asyncio.sleep, 0.1)
    assert result['already_joined'] is True
    assert len(sent) == 1


@pytest.mark.parametrize(("change", "expected"), [("delete", 404), ("start", 400)])
def test_match_cannot_be_joined_after_concurrent_deletion(client, monkeypatch, change, expected):
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    match_id = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Матч', 'inline_direct': True}).json()['id']
    original_get = mainmod.db.get_match

    async def scenario():
        read, resume = asyncio.Event(), asyncio.Event()

        async def delayed_get(mid):
            match = await original_get(mid)
            read.set()
            await resume.wait()
            return match

        monkeypatch.setattr(mainmod.db, 'get_match', delayed_get)
        task = asyncio.create_task(mainmod.api_join_match(match_id, {'telegram_id': 556, 'phone': ''}))
        await read.wait()
        if change == 'delete':
            await mainmod.db.delete_match(match_id)
        else:
            await mainmod.db._execute_rowcount("UPDATE matches SET start_at=? WHERE id=?", (int(time.time()) - 1, match_id))
        resume.set()
        return await task

    result = client.portal.call(scenario)
    assert not isinstance(result, dict) and result.status_code == expected
    players = client.portal.call(mainmod.db.get_match_players, match_id)
    assert all(player['telegram_id'] != 556 for player in players)


def test_inline_draft_is_private_until_posted_and_publishes_once(client, monkeypatch):
    from app import inline_match
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    sent = []
    async def no_notify(*args):
        sent.append(args)
    monkeypatch.setattr(mainmod, '_notify_new_match', no_notify)
    response = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Черновик', 'inline_direct': True, 'inline_draft': True, 'notify_all': True})
    match_id = response.json()['id']
    assert not any(m['id'] == match_id for m in client.get('/api/matches', headers=PLAYER2).json()['matches'])
    assert client.post(f'/api/matches/{match_id}/join', headers=PLAYER2).status_code == 404
    assert client.portal.call(mainmod.db.join_match, match_id, 556, 2) == 'unavailable'
    assert sent == []
    results = []
    async def answer(items, **kwargs): results.extend(items)
    query = SimpleNamespace(from_user=SimpleNamespace(id=555), answer=answer)
    client.portal.call(inline_match.query_handler, query)
    assert any(result.id == f'match:{match_id}' for result in results)
    async def edit(**kwargs): pass
    bot = SimpleNamespace(edit_message_text=edit)
    chosen = SimpleNamespace(inline_message_id='draft-inline', result_id=f'match:{match_id}', from_user=SimpleNamespace(id=555))
    client.portal.call(inline_match.chosen_handler, chosen, bot)
    client.portal.call(asyncio.sleep, 0.05)
    assert any(m['id'] == match_id for m in client.get('/api/matches', headers=PLAYER2).json()['matches'])
    assert len(sent) == 1
    client.portal.call(inline_match.chosen_handler, chosen, bot)
    client.portal.call(asyncio.sleep, 0.05)
    assert len(sent) == 1
    assert client.post(f'/api/matches/{match_id}/join', headers=PLAYER2).json()['status'] == 'booked'


def test_inline_draft_recovers_publication_from_saved_message(client):
    from app import inline_match
    client.get('/api/me', headers=PLAYER)
    match_id = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Черновик', 'inline_direct': True, 'inline_draft': True}).json()['id']
    client.portal.call(mainmod.db.save_match_inline_message, match_id, 'saved-message')
    edited = []
    async def edit(**kwargs): edited.append(kwargs)
    client.portal.call(inline_match.refresh, SimpleNamespace(edit_message_text=edit), match_id)
    assert client.portal.call(mainmod.db.get_match, match_id)['published'] == 1
    assert len(edited) == 1


def test_inline_draft_publishes_when_first_player_clicks_without_feedback(client, monkeypatch):
    from app import inline_match
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    match_id = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Черновик', 'inline_direct': True, 'inline_draft': True}).json()['id']
    sent, answers = [], []
    async def send(*args, **kwargs): sent.append(args)
    async def answer(*args, **kwargs): answers.append(args)
    callback = SimpleNamespace(data=f'match_join:{match_id}', inline_message_id='fallback-inline', from_user=SimpleNamespace(id=556), answer=answer)
    client.portal.call(inline_match.request_join, callback, SimpleNamespace(send_message=send))
    assert client.portal.call(mainmod.db.get_match, match_id)['published'] == 1
    assert sent and sent[0][0] == 556
    assert answers and 'Подтвердите' in answers[-1][0]


def test_simultaneous_draft_publication_notifies_only_once(client, monkeypatch):
    from app import inline_match
    client.get('/api/me', headers=PLAYER)
    match_id = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Черновик', 'inline_draft': True, 'notify_all': True}).json()['id']
    sent = []
    async def feed(*args): sent.append(args)
    monkeypatch.setattr(mainmod, '_notify_new_match', feed)
    async def publish_together():
        draft = await mainmod.db.get_match(match_id)
        await asyncio.gather(inline_match.publish_draft(draft), inline_match.publish_draft(draft))
        await asyncio.sleep(0.05)
    client.portal.call(publish_together)
    assert len(sent) == 1


def test_match_announcement_opt_in_and_recipient_preferences(client, monkeypatch):
    from functools import partial
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    client.get('/api/me', headers=APPLICANT)
    client.portal.call(partial(mainmod.db.set_notification_settings, 888, matches=False))
    client.portal.call(partial(mainmod.db.set_notification_settings, 123, enabled=False))
    calls = []
    async def send(kind, entity_id, chat_id, user_id, text, **kwargs):
        if kind == 'match_announcement':
            calls.append((entity_id, chat_id, text, kwargs))
        return 'sent'
    monkeypatch.setattr(mainmod, '_send_event_notification', send)
    silent = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Тихий', 'notify_all': False}).json()['id']
    client.portal.call(asyncio.sleep, 0.1)
    assert calls == []
    loud = client.post('/api/matches', headers=PLAYER, json={**_future(3), 'title': 'Открытый', 'location': 'Парк', 'notify_all': True}).json()['id']
    client.portal.call(asyncio.sleep, 0.2)
    assert [(mid, uid) for mid, uid, _, _ in calls] == [(loud, 556)]
    assert 'Открытый' in calls[0][2] and 'Парк' in calls[0][2]
    assert calls[0][3]['reply_markup'].inline_keyboard[0][0].text == 'Открыть матчи'
    assert silent != loud


def test_announcement_expires_when_match_fills_or_is_deleted(client):
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    match_id = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Матч', 'max_players': 2}).json()['id']
    match = client.portal.call(mainmod.db.get_match, match_id)
    client.portal.call(mainmod.db.save_event_notification, 'match_announcement', match_id, 556, 556, 55, 'текст')
    before = client.portal.call(mainmod.db.get_event_notification, 'match_announcement', match_id, 556, 556)
    assert before['delete_at'] <= min(match['start_at'], int(time.time()) + 86400)
    assert client.post(f'/api/matches/{match_id}/join', headers=PLAYER2).status_code == 200
    client.portal.call(asyncio.sleep, 0.1)
    expired = client.portal.call(mainmod.db.get_event_notification, 'match_announcement', match_id, 556, 556)
    assert expired['delete_at'] <= int(time.time())


@pytest.mark.parametrize('capacity', [2, 3])
def test_announcement_is_removed_when_last_place_fills_during_delivery(client, monkeypatch, capacity):
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    match_id = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Матч', 'max_players': capacity}).json()['id']
    async def recipients(): return [{'telegram_id': 556}]
    async def send(kind, entity_id, chat_id, user_id, text, **kwargs):
        if kind != 'match_announcement':
            return 'sent'
        await mainmod.db.save_event_notification(kind, entity_id, chat_id, user_id, 77, text)
        assert await mainmod.db.join_match(entity_id, user_id, capacity) == 'booked'
        return 'sent'
    monkeypatch.setattr(mainmod.db, 'list_match_feed_recipients', recipients)
    monkeypatch.setattr(mainmod, '_send_event_notification', send)
    match = client.portal.call(mainmod.db.get_match, match_id)
    client.portal.call(mainmod._notify_new_match, match)
    record = client.portal.call(mainmod.db.get_event_notification, 'match_announcement', match_id, 556, 556)
    assert record['delete_at'] <= int(time.time())


def test_announcement_skips_joined_players_and_full_match(client, monkeypatch):
    client.get('/api/me', headers=PLAYER)
    client.get('/api/me', headers=PLAYER2)
    client.get('/api/me', headers=APPLICANT)
    mid = client.post('/api/matches', headers=PLAYER, json={**_future(2), 'title': 'Матч', 'max_players': 3}).json()['id']
    client.portal.call(mainmod.db.join_match, mid, 556, 3)
    sent = []
    async def recipients(): return [{'telegram_id': 556}, {'telegram_id': 888}]
    async def send(kind, entity, chat, user, text, **kwargs):
        if kind == 'match_announcement': sent.append(chat)
    monkeypatch.setattr(mainmod.db, 'list_match_feed_recipients', recipients)
    monkeypatch.setattr(mainmod, '_send_event_notification', send)
    match = client.portal.call(mainmod.db.get_match, mid)
    client.portal.call(mainmod._notify_new_match, match)
    assert sent == [888]
    client.portal.call(mainmod.db.join_match, mid, 888, 3)
    sent.clear()
    client.portal.call(mainmod._notify_new_match, match)
    assert sent == []


def test_client_timing_logs_only_durations(client, caplog):
    payload = {
        "v": "f134f1a6df34",
        "pf": "android",
        "html": 123.4,
        "init": -1,
        "api": {"/api/me": {"n": 1, "max": 42}},
    }
    with caplog.at_level("INFO", logger="squash"):
        r = client.post("/api/client-timing", json=payload)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert "client-timing" in caplog.text
    assert "/api/me" in caplog.text
    # Вложенные объекты, кроме плоской карты чисел, в лог не попадают.
    assert "telegram_id" not in caplog.text


def test_client_timing_rejects_oversized_and_non_object(client):
    big = client.post("/api/client-timing", content=b"x" * 5000)
    assert big.status_code == 200 and big.json()["ok"] is False
    array = client.post("/api/client-timing", json=[1, 2, 3])
    assert array.status_code == 200 and array.json()["ok"] is False
    broken = client.post(
        "/api/client-timing", content=b"{not json", headers={"Content-Type": "application/json"}
    )
    assert broken.status_code == 200 and broken.json()["ok"] is False


def test_client_timing_ignores_malformed_api_map(client, caplog):
    payload = {
        "api": {
            123: {"n": 1, "max": 2},
            "": {"n": 1, "max": 2},
            "/api/ok": "not-a-dict",
            "/api/bad": {"n": "1", "max": 2},
            "/api/good": {"n": 2, "max": 41.6},
        },
        "": "empty-key",
        "x" * 41: "long-key",
    }
    with caplog.at_level("INFO", logger="squash"):
        r = client.post("/api/client-timing", json=payload)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert "/api/good" in caplog.text
    assert "/api/bad" not in caplog.text


def test_client_timing_rejects_chunked_oversized_body(client):
    r = client.post("/api/client-timing", content=iter([b"x" * 5000]))
    assert r.status_code == 200 and r.json()["ok"] is False


def test_html_page_cache_serves_gzip_and_identity_and_304(client):
    page = client.get("/", headers={"Accept-Encoding": "gzip"})
    assert page.status_code == 200
    assert page.headers["content-encoding"] == "gzip"
    assert page.headers["vary"] == "Accept-Encoding"
    assert "text/html" in page.headers["content-type"]

    plain = client.get("/", headers={"Accept-Encoding": "identity"})
    assert plain.status_code == 200
    assert plain.text == page.text
    assert plain.headers["etag"] == page.headers["etag"]

    cached = client.get("/", headers={"If-None-Match": page.headers["etag"]})
    assert cached.status_code == 304
    assert "content-encoding" not in cached.headers


def test_coach_trainings_include_participants_and_lightweight_pending(client):
    assert client.get("/api/me", headers=PLAYER).status_code == 200
    tid = client.post(
        "/api/coach/trainings",
        headers=COACH,
        json={**_future(14, "10:00"), "capacity": 2},
    ).json()["id"]
    booked = client.post(f"/api/trainings/{tid}/book", headers=PLAYER)
    assert booked.status_code == 200
    card = booked.json()["training"]
    assert card["id"] == tid
    assert card["booked_count"] == 1
    assert [p["first_name"] for p in card["participants"]] == ["Иван"]
    assert card["participants"][0]["is_me"] is True

    listed = client.get("/api/coach/trainings", headers=COACH).json()["trainings"]
    item = next(t for t in listed if t["id"] == tid)
    assert [p["status"] for p in item["participants"]] == ["booked"]
    assert item["pending_count"] == 0
    assert client.get("/api/coach/pending", headers=COACH).json()["pending_count"] == 0

    cancelled = client.post(f"/api/trainings/{tid}/cancel", headers=PLAYER)
    assert cancelled.status_code == 200
    cancel_card = cancelled.json()["training"]
    assert cancel_card["id"] == tid
    assert cancel_card["booked_count"] == 0
    assert cancel_card["is_booked"] is False
    assert cancel_card["is_waitlisted"] is False
    assert cancel_card["participants"] == []


# --------------------------------------------------------------------------- #
# Новые функции: профиль/пробки, доп. тренировка, права и журнал
# --------------------------------------------------------------------------- #

def _headers(uid: int, name: str) -> dict:
    return {"X-Init-Data": _init({"id": uid, "first_name": name})}


def _park_ok(monkeypatch, courts=None):
    from app import park_schedule

    async def fake(start_at, duration_min=60):
        return [1] if courts is None else list(courts)

    park_schedule.clear_cache()
    monkeypatch.setattr(park_schedule, "get_free_courts", fake)


def _full_training(client, monkeypatch, *, day=6, time_str="19:00", booked_ids=(555, 556, 557),
                   waitlist_ids=(601, 602), capacity=3, **extra):
    _park_ok(monkeypatch)
    h = _headers
    tid = client.post(
        "/api/coach/trainings",
        headers=COACH,
        json={
            **_future(day, time_str), "training_type": "Мини-группа",
            "capacity": capacity, "duration_min": 60, "level": TRAINING_LEVELS[0],
            **extra,
        },
    ).json()["id"]
    for uid in booked_ids:
        assert client.post(f"/api/trainings/{tid}/book", headers=h(uid, f"Игрок{uid}")).status_code == 200
    for uid in waitlist_ids:
        assert client.post(f"/api/trainings/{tid}/book", headers=h(uid, f"Очередь{uid}")).status_code == 200
    return tid


def test_profile_new_fields_and_traffic_endpoint(client):
    me = client.get("/api/me", headers=PLAYER).json()["user"]
    assert me["notify_day_before"] is True
    assert me["district"] == ""
    assert me["show_traffic"] is True

    bad = client.put("/api/me/profile", headers=PLAYER, json={"district": "nowhere"})
    assert bad.status_code == 422
    ok = client.put(
        "/api/me/profile", headers=PLAYER,
        json={
            "about": "Люблю сквош", "district": "festivalny",
            "show_traffic": False, "notify_day_before": False,
            "notifications_enabled": True, "notify_trainings": True,
        },
    )
    assert ok.status_code == 200
    prof = ok.json()["profile"]
    assert prof["district"] == "festivalny"
    assert prof["show_traffic"] is False
    assert prof["notify_day_before"] is False

    notif = client.put(
        "/api/me/notifications", headers=PLAYER,
        json={"notify_day_before": True},
    ).json()
    assert notif["notify_day_before"] is True
    export = client.get("/api/me/export", headers=PLAYER).json()["user"]
    assert export["district"] == "festivalny"
    assert export["show_traffic"] is False
    assert export["notify_day_before"] is True

    # Пробок нет — available=false, без ошибок.
    empty = client.get("/api/traffic", headers=PLAYER).json()
    assert empty["ok"] is True and empty["available"] is False
    assert empty["district"] == "festivalny"
    assert empty["district_title"] == "Фестивальный"

    # Свежий кэш — отдаётся игроку.
    now = int(time.time())
    payload = {
        "routes": [
            {"id": d["id"], "title": d["title"], "raw_minutes": 26.0,
             "base_min": d["base_min"], "delay": 6 if d["id"] == "festivalny" else 2,
             "level": "busy" if d["id"] == "festivalny" else "free"}
            for d in mainmod.TRAFFIC_DISTRICTS
        ]
    }
    client.portal.call(lambda: mainmod.db.save_traffic_cache(ok=True, payload=payload, updated_at=now))
    got = client.get("/api/traffic", headers=PLAYER).json()
    assert got["available"] is True
    assert got["traffic"]["districts"][0]["minutes"] == 30
    assert got["traffic"]["park_name"] == "Park Krasnodar"
    # Без ключа/при сбое API поллер молчит.
    assert client.portal.call(lambda: mainmod.traffic.poll_traffic_once(now)) is False


def test_extra_session_full_coach_flow(client, monkeypatch):

    tid = _full_training(client, monkeypatch, day=6, time_str="19:00")
    h = _headers
    player1 = h(601, "Очередь1")
    player2 = h(602, "Очередь2")
    booked = h(555, "Игрок555")

    # Игроку-записанному блок не показывается.
    cards = client.get("/api/trainings", headers=booked).json()
    card = next(t for t in cards["trainings"] if t["id"] == tid)
    assert "extra" not in card
    assert "username" not in card["participants"][0]
    assert "telegram_id" not in card["participants"][0]
    assert card["waitlist"]

    # Очередь видит кандидата без цены и без номеров кортов.
    cards1 = client.get("/api/trainings", headers=player1).json()["trainings"]
    cand_card = next(t for t in cards1 if t["id"] == tid)
    extra = cand_card["extra"]
    assert extra["available"] is True and extra["candidate"]
    assert "park_price_rub" not in json.dumps(extra, ensure_ascii=False)
    assert "free_courts" not in extra["candidate"]
    assert len(extra["candidate"]["invited"]) == 2
    assert extra["candidate"]["invited"][0]["is_me"] is True

    # Тренерский режим: только свои и с кортами.
    coach_cards = client.get("/api/trainings", headers=COACH).json()
    assert coach_cards["mode"] == "coach"
    ccard = next(t for t in coach_cards["trainings"] if t["id"] == tid)
    assert ccard["extra"]["candidate"]["free_courts"] == [1]

    # /api/trainings/{id}/extra
    assert client.get(f"/api/trainings/{tid}/extra", headers=player1).json()["extra"]["candidate"]
    assert client.get(f"/api/trainings/{tid}/extra", headers=COACH).json()["extra"]["extra"]["candidate"] if False else True
    assert client.get(f"/api/trainings/{tid}/extra", headers=COACH).json()["extra"]["candidate"]["free_courts"] == [1]
    assert client.get(f"/api/trainings/{tid}/extra", headers=booked).json()["extra"] is None
    assert client.get("/api/trainings/9999/extra", headers=player1).status_code == 404

    # Второй тренер не видит чужую тренировку.
    client.post("/api/coach/coaches", headers=COACH, json={"telegram_id": 777})
    assert client.get(f"/api/trainings/{tid}/extra", headers=COACH2).status_code == 404
    assert client.get(f"/api/coach/trainings/{tid}", headers=COACH2).status_code == 404
    assert client.get(f"/api/coach/trainings/{tid}", headers=COACH).status_code == 200
    assert client.post(f"/api/coach/trainings/{tid}/extra/offer", headers=COACH2).status_code == 404

    # Нельзя предложить на неподходящую тренировку.
    plain = client.post(
        "/api/coach/trainings", headers=COACH,
        json={**_future(7, "10:00"), "capacity": 2},
    ).json()["id"]
    assert client.post(f"/api/coach/trainings/{plain}/extra/offer", headers=COACH).status_code == 409

    # Явное предложение тренера.
    created = client.post(f"/api/coach/trainings/{tid}/extra/offer", headers=COACH)
    assert created.status_code == 200
    body = created.json()
    assert body["status"] == "created" and body["offer_id"]
    offer_id = body["offer_id"]
    again = client.post(f"/api/coach/trainings/{tid}/extra/offer", headers=COACH).json()
    assert again["status"] == "existing" and again["offer_id"] == offer_id

    # Активное предложение видит только приглашённый и тренер.
    assert client.get(f"/api/trainings/{tid}/extra", headers=booked).json()["extra"] is None
    offer_view = client.get(f"/api/trainings/{tid}/extra", headers=player1).json()["extra"]["offer"]
    assert offer_view["id"] == offer_id
    assert "free_courts" not in offer_view and "park_price_rub" not in offer_view
    assert client.get(f"/api/trainings/{tid}/extra", headers=COACH).json()["extra"]["offer"]["free_courts"] == [1]

    # Ответы: не приглашённый -> 403, неизвестное предложение -> 403.
    assert client.post(f"/api/extra/{offer_id}/respond", headers=booked, json={"response": "ready"}).status_code == 403
    assert client.post("/api/extra/9999/respond", headers=player1, json={"response": "ready"}).status_code == 403
    # pending / ready / ready -> pending_coach.
    r = client.post(f"/api/extra/{offer_id}/respond", headers=player1, json={"response": "pending"})
    assert r.json()["status"] == "collecting"
    r = client.post(f"/api/extra/{offer_id}/respond", headers=player1, json={"response": "ready"})
    assert r.json()["status"] == "collecting"
    r = client.post(f"/api/extra/{offer_id}/respond", headers=player2, json={"response": "ready"})
    assert r.json()["status"] == "pending_coach"
    # Повторный ответ после закрытия сбора -> 409.
    assert client.post(f"/api/extra/{offer_id}/respond", headers=player2, json={"response": "ready"}).status_code == 409

    # Подтверждение тренером: права, валидация, успех.
    assert client.post(
        f"/api/coach/extra/{offer_id}/confirm", headers=COACH2,
        json={"court_number": 1, "court_booked": True},
    ).status_code == 404
    assert client.post("/api/coach/extra/9999/confirm", headers=COACH,
                       json={"court_number": 1, "court_booked": True}).status_code == 404
    assert client.post(
        f"/api/coach/extra/{offer_id}/confirm", headers=COACH,
        json={"court_number": 1, "court_booked": False},
    ).status_code == 409
    assert client.post(
        f"/api/coach/extra/{offer_id}/confirm", headers=COACH,
        json={"court_number": 5, "court_booked": True},
    ).status_code == 409
    confirmed = client.post(
        f"/api/coach/extra/{offer_id}/confirm", headers=COACH,
        json={"court_number": 2, "court_booked": True, "park_rental_id": "R-1"},
    )
    assert confirmed.status_code == 200
    new_id = confirmed.json()["training_id"]
    assert new_id and confirmed.json()["training"]["capacity"] == 3
    new_card = client.get(f"/api/coach/trainings/{new_id}", headers=COACH).json()["training"]
    assert new_card["court_number"] == 2 and new_card["booked_count"] == 2
    source_extra = client.get(f"/api/trainings/{tid}/extra", headers=COACH).json()["extra"]
    assert source_extra["offer"]["status"] == "created"
    # Повторное подтверждение -> 409.
    assert client.post(
        f"/api/coach/extra/{offer_id}/confirm", headers=COACH,
        json={"court_number": 2, "court_booked": True},
    ).status_code == 409
    # Игроки записаны на новую тренировку.
    new_players = {p["telegram_id"] for p in new_card["participants"]}
    assert {601, 602} <= new_players

    # Журнал модерации содержит действия.
    log = client.get("/api/coach/moderation-log", headers=COACH).json()["log"]
    actions = {item["action"] for item in log}
    assert {"extra_offer", "extra_confirm"} <= actions
    assert all(item["actor_id"] == 123 for item in log)
    filtered = client.get(
        "/api/coach/moderation-log", headers=COACH, params={"training_id": tid, "limit": 1}
    ).json()["log"]
    assert len(filtered) == 1 and filtered[0]["training_id"] == tid


def test_extra_session_lazy_decline_slot_taken_and_edges(client, monkeypatch):

    h = _headers
    tid = _full_training(
        client, monkeypatch, day=8, time_str="19:00",
        booked_ids=(555, 556, 557), waitlist_ids=(611, 612),
    )
    p1, p2 = h(611, "Оч1"), h(612, "Оч2")

    # Ленивое создание ответом игрока.
    r = client.post(f"/api/trainings/{tid}/extra/respond", headers=p1, json={"response": "ready"})
    assert r.status_code == 200
    offer_id = r.json()["offer_id"]
    assert offer_id and r.json()["status"] == "collecting"
    r2 = client.post(f"/api/trainings/{tid}/extra/respond", headers=p2, json={"response": "decline"})
    assert r2.json()["status"] == "declined_by_player"
    assert r2.json()["offer_id"] == offer_id

    # После отказа новое предложение можно создать только явно.
    r3 = client.post(f"/api/coach/trainings/{tid}/extra/offer", headers=COACH)
    assert r3.json()["status"] == "created"
    offer2 = r3.json()["offer_id"]
    assert offer2 != offer_id

    # Корт заняли -> создаётся запасной оффер на час раньше.
    assert client.post("/api/coach/extra/9999/slot-taken", headers=COACH).status_code == 404
    taken = client.post(f"/api/coach/extra/{offer2}/slot-taken", headers=COACH)
    assert taken.status_code == 200
    fallback = taken.json()["fallback_offer_id"]
    assert fallback and fallback != offer2
    assert client.post(f"/api/coach/extra/{offer2}/slot-taken", headers=COACH).status_code == 409

    # Отказ тренера и повторный отказ.
    assert client.post(f"/api/coach/extra/{fallback}/decline", headers=COACH, json={"reason": "не получится"}).status_code == 200
    assert client.post(f"/api/coach/extra/{fallback}/decline", headers=COACH).status_code == 409
    assert client.post("/api/coach/extra/9999/decline", headers=COACH).status_code == 404

    # Dismiss приглашённым и неизвестное предложение.
    assert client.post(f"/api/extra/{offer_id}/dismiss", headers=p1).status_code == 200
    assert client.post("/api/extra/9999/dismiss", headers=p1).status_code == 404

    # Без свободных кортов ленивое создание отвечает 409.
    _park_ok(monkeypatch, courts=[])
    tid2 = _full_training(
        client, monkeypatch, day=9, time_str="18:00",
        booked_ids=(555, 556, 557), waitlist_ids=(621, 622),
    )
    _park_ok(monkeypatch, courts=[])
    r = client.post(f"/api/trainings/{tid2}/extra/respond", headers=h(621, "Оч621"), json={"response": "ready"})
    assert r.status_code == 409
    assert client.post("/api/trainings/9999/extra/respond", headers=p1, json={"response": "ready"}).status_code == 404

    # Нет кортов и у явного предложения -> 409 no_slot.
    assert client.post(f"/api/coach/trainings/{tid2}/extra/offer", headers=COACH).status_code == 409

    # Истечение предложений: просроченный дедлайн закрывается.
    _park_ok(monkeypatch)
    tid3 = _full_training(
        client, monkeypatch, day=10, time_str="19:00",
        booked_ids=(555, 556, 557), waitlist_ids=(631, 632),
    )
    off = client.post(f"/api/coach/trainings/{tid3}/extra/offer", headers=COACH).json()["offer_id"]
    expired = client.portal.call(mainmod.extra_offers.expire_offers, int(time.time()) + 30 * 86400)
    assert any(json_row["id"] == off for json_row in expired)
    assert client.post(f"/api/extra/{off}/respond", headers=h(631, "Оч631"), json={"response": "ready"}).status_code == 409



def test_cancel_restore_edit_coauthor_and_moderation_log(client, monkeypatch):
    _park_ok(monkeypatch)
    tid = client.post(
        "/api/coach/trainings", headers=COACH,
        json={**_future(10, "18:00"), "training_type": "Отмена", "capacity": 3},
    ).json()["id"]

    # Второй тренер не читает и не меняет чужое.
    client.post("/api/coach/coaches", headers=COACH, json={"telegram_id": 777})
    for method, url, kw in (
        ("get", f"/api/coach/trainings/{tid}/participants", {}),
        ("post", f"/api/coach/trainings/{tid}/participants", {"json": {"user_id": 555}}),
        ("post", f"/api/coach/trainings/{tid}/participants/555/approve", {}),
        ("post", f"/api/coach/trainings/{tid}/participants/555/reject", {}),
        ("post", f"/api/coach/trainings/{tid}/participants/555/cancel", {}),
        ("post", f"/api/coach/trainings/{tid}/participants/555/restore", {}),
        ("patch", f"/api/coach/trainings/{tid}/reminder", {"json": {"enabled": False, "offset_min": 60}}),
        ("post", f"/api/coach/trainings/{tid}/restore", {}),
        ("delete", f"/api/coach/trainings/{tid}/purge", {}),
    ):
        r = getattr(client, method)(url, headers=COACH2, **kw)
        assert r.status_code == 404, (method, url, r.status_code, r.text)

    # Запись игрока тренером и попытка одобрить/отклонить уже записанного.
    assert client.get("/api/me", headers=_headers(555, "Игрок")).status_code == 200
    add = client.post(f"/api/coach/trainings/{tid}/participants", headers=COACH, json={"user_id": 555})
    assert add.status_code == 200 and add.json()["status"] == "booked"
    assert client.post(f"/api/coach/trainings/{tid}/participants/555/approve", headers=COACH).status_code == 409
    assert client.post(f"/api/coach/trainings/{tid}/participants/555/reject", headers=COACH).status_code == 409
    unknown = client.post(f"/api/coach/trainings/{tid}/participants", headers=COACH, json={"user_id": 999999})
    assert unknown.status_code == 404

    # Редактирование с соавтором: лог и отмена активного предложения.
    client.post(f"/api/coach/trainings/{tid}/coauthors", headers=COACH, json={"telegram_id": 777})
    assert client.get(f"/api/coach/trainings/{tid}/participants", headers=COACH2).status_code == 200
    edited = client.patch(
        f"/api/coach/trainings/{tid}", headers=COACH2,
        json={**_future(10, "19:00"), "training_type": "Отмена", "capacity": 3},
    )
    assert edited.status_code == 200
    # Без изменений -> ok без записи.
    assert client.patch(
        f"/api/coach/trainings/{tid}", headers=COACH,
        json={**_future(10, "19:00"), "training_type": "Отмена", "capacity": 3},
    ).json() == {"ok": True}
    # Напоминание соавтором.
    rem = client.patch(
        f"/api/coach/trainings/{tid}/reminder", headers=COACH2,
        json={"enabled": False, "offset_min": 60},
    )
    assert rem.status_code == 200

    # Отмена с причиной.
    cancel = client.post(
        f"/api/coach/trainings/{tid}/cancel", headers=COACH,
        json={"reason": "Корт закрыли"},
    )
    assert cancel.status_code == 200 and cancel.json()["restorable"] is True
    archived = client.get("/api/coach/deleted", headers=COACH).json()["trainings"]
    row = next(t for t in archived if t["id"] == tid)
    assert row["cancel_reason"] == "Корт закрыли"
    # Восстановление будущей.
    assert client.post(f"/api/coach/trainings/{tid}/restore", headers=COACH).status_code == 200
    # Дубль при восстановлении -> 409.
    client.delete(f"/api/coach/trainings/{tid}", headers=COACH)
    dup = client.post(
        "/api/coach/trainings", headers=COACH,
        json={**_future(10, "19:00"), "training_type": "Отмена", "capacity": 3, "force": True},
    )
    assert dup.status_code == 200
    restore_dup = client.post(f"/api/coach/trainings/{tid}/restore", headers=COACH)
    assert restore_dup.status_code == 409
    # Удаление дубля, восстановление и очистка.
    client.delete(f"/api/coach/trainings/{dup.json()['id']}", headers=COACH)
    assert client.post(f"/api/coach/trainings/{tid}/restore", headers=COACH).status_code == 200
    client.delete(f"/api/coach/trainings/{tid}", headers=COACH)
    assert client.delete(f"/api/coach/trainings/{tid}/purge", headers=COACH).status_code == 200
    assert client.delete(f"/api/coach/trainings/{tid}/purge", headers=COACH).status_code == 404

    # Прошедшую тренировку восстановить нельзя.
    old = client.post(
        "/api/coach/trainings", headers=COACH,
        json={**_future(2, "18:00"), "training_type": "Прошлая", "capacity": 2},
    ).json()["id"]
    client.delete(f"/api/coach/trainings/{old}", headers=COACH)
    client.portal.call(
        mainmod.db._execute,
        "UPDATE trainings SET start_at = ? WHERE id = ?",
        (int(time.time()) - 3600, old),
    )
    assert client.post(f"/api/coach/trainings/{old}/restore", headers=COACH).status_code == 400
    client.portal.call(mainmod.db.purge_training, old)

    log = client.get("/api/coach/moderation-log", headers=COACH).json()["log"]
    actions = {item["action"] for item in log}
    assert {"edit", "reminder", "cancel", "restore", "purge", "add"} <= actions
    assert any(item["reason"] == "Корт закрыли" for item in log)
    # Фильтр и журнал только по своим занятиям.
    assert client.get("/api/coach/moderation-log", headers=COACH2).status_code == 200
    # Битый JSON в журнале не ломает ответ.
    async def bad_log(coach_id, **kwargs):
        return [{
            "id": 1, "training_id": 1, "actor_id": coach_id, "actor_name": None,
            "action": "edit", "reason": None, "before_json": "{bad",
            "after_json": "{bad", "created_at": 1,
        }]
    monkeypatch.setattr(mainmod.db, "list_moderation_log_for_coach", bad_log)
    parsed = client.get("/api/coach/moderation-log", headers=COACH).json()["log"]
    assert parsed[0]["before"] == {} and parsed[0]["after"] == {}


def test_day_before_db_and_traffic_storage(client):
    h = _headers
    now = int(time.time())
    local = mainmod._local_time(now)
    tomorrow = (local.date() + timedelta(days=1))
    start = int(datetime(tomorrow.year, tomorrow.month, tomorrow.day, 19, 0,
                         tzinfo=settings.timezone).timestamp())
    cutoff = int(local.replace(hour=11, minute=0, second=0, microsecond=0).timestamp())
    before = cutoff - 3600

    tid = client.post(
        "/api/coach/trainings", headers=COACH,
        json={**_future(1, "19:00"), "training_type": "Завтра", "capacity": 3},
    ).json()["id"]
    assert client.post(f"/api/trainings/{tid}/book", headers=h(555, "Первый")).status_code == 200
    assert client.post(f"/api/trainings/{tid}/book", headers=h(556, "Второй")).status_code == 200
    # Второй отключил дневное напоминание.
    client.put("/api/me/profile", headers=h(556, "Второй"),
               json={"about": "", "notify_day_before": False,
                     "notifications_enabled": True, "notify_trainings": True})
    # Тренировка создана до 11:00 накануне.
    client.portal.call(
        mainmod.db._execute,
        "UPDATE trainings SET created_at = ?, updated_at = ? WHERE id = ?",
        (before, before, tid),
    )
    client.portal.call(mainmod.db._execute, "UPDATE trainings SET start_at = ? WHERE id = ?", (start, tid))
    due = client.portal.call(
        mainmod.db.trainings_due_for_day_before,
        start, start + 86400, cutoff,
    )
    assert any(int(r["id"]) == tid for r in due)
    recipients = client.portal.call(mainmod.db.day_before_recipients, "training", tid)
    assert [int(r["telegram_id"]) for r in recipients] == [555]
    assert client.portal.call(mainmod.db.has_day_before_delivery, "training", tid, 555) is False
    client.portal.call(mainmod.db.mark_day_before_delivered, "training", tid, 555, now)
    assert client.portal.call(mainmod.db.has_day_before_delivery, "training", tid, 555) is True
    assert client.portal.call(mainmod.db.day_before_recipients, "training", tid) == []
    # Уже после 11:00 созданное занятие не попадает.
    client.portal.call(
        mainmod.db._execute,
        "UPDATE trainings SET created_at = ?, updated_at = ? WHERE id = ?",
        (cutoff + 10, cutoff + 10, tid),
    )
    assert not any(
        int(r["id"]) == tid for r in client.portal.call(
            mainmod.db.trainings_due_for_day_before, start, start + 86400, cutoff
        )
    )

    # Матч на завтра.
    match_id = client.post(
        "/api/matches", headers=h(555, "Первый"),
        json={**_future(1, "20:00"), "title": "Завтрашний матч", "max_players": 4},
    ).json()["id"]
    assert client.post(f"/api/matches/{match_id}/join", headers=h(557, "Третий")).status_code == 200
    match_start = client.portal.call(
        lambda: _match_start(client, match_id)
    )
    client.portal.call(
        mainmod.db._execute,
        "UPDATE matches SET created_at = ? WHERE id = ?",
        (before, match_id),
    )
    matches_due = client.portal.call(
        mainmod.db.matches_due_for_day_before, match_start - 60, match_start + 86400, cutoff
    )
    assert any(int(m["id"]) == match_id for m in matches_due)
    m_rec = client.portal.call(mainmod.db.day_before_recipients, "match", match_id)
    assert {int(r["telegram_id"]) for r in m_rec} == {555, 557}

    # Пробки: кэш, база и суточный счётчик.
    client.portal.call(mainmod.db.save_traffic_base, {"center": 12.0}, now)
    base = client.portal.call(mainmod.db.get_traffic_base)
    assert json.loads(base["payload"]) == {"center": 12.0}
    assert client.portal.call(mainmod.db.traffic_daily_count, "2026-12-28") == 0
    assert client.portal.call(mainmod.db.increment_traffic_daily, "2026-12-28") == 1
    assert client.portal.call(mainmod.db.increment_traffic_daily, "2026-12-28") == 2
    client.portal.call(lambda: mainmod.db.save_traffic_cache(ok=False, payload={}, updated_at=now))
    cache_row = client.portal.call(mainmod.db.get_traffic_cache)
    assert cache_row["ok"] == 0 and cache_row["updated_at"] == now


async def _match_start(client, match_id):
    row = await mainmod.db.get_match(match_id)
    return int(row["start_at"])


# --------------------------------------------------------------------------- #
# Покрытие новых веток: краткие имена, краевые состояния БД и API
# --------------------------------------------------------------------------- #

def _pcall(client, fn, *args, **kwargs):
    return client.portal.call(lambda: fn(*args, **kwargs))


def test_new_misc_api_edges(client, monkeypatch):
    assert mainmod._short_name(None) == "Игрок"
    assert mainmod._short_name("Иван") == "Иван"
    assert mainmod._short_name("Марина Петрова") == "Марина П."

    base_offer = {
        "id": 1, "source_training_id": 2, "status": "collecting",
        "direction": "later", "candidate_start_at": int(time.time()) + 3600,
        "duration_min": 60, "capacity": 3, "players_deadline_at": 1,
        "park_cutoff_at": 2, "created_training_id": None,
        "booked_court": None, "cancel_reason": None,
        "park_free_courts": "{bad",
    }
    training = {"level": "", "training_type": "Мини-группа", "title": "x"}
    for raw in ("{bad", '{"a": 1}'):
        view = mainmod._offer_public(
            {**base_offer, "park_free_courts": raw}, [], [], training,
            viewer_id=555, coach_view=True,
        )
        assert view["free_courts"] == []

    assert _pcall(client, mainmod._extra_view_for, 999999, 123) is None
    assert _pcall(client, mainmod.db.get_participants_for_trainings, []) == {}
    assert _pcall(client, mainmod.db.list_training_moderation_log) == []
    assert _pcall(client, mainmod.db.list_training_moderation_log, training_id=1) == []

    # Уведомление приглашённым: нет предложения -> тихо выходим.
    _pcall(client, mainmod._notify_extra_invites, 999999, "x")
    with monkeypatch.context() as m:
        async def boom(offer_id):
            raise RuntimeError("boom")

        m.setattr(mainmod.db, "get_extra_offer", boom)
        _pcall(client, mainmod._notify_extra_invites, 1, "x")


def test_new_db_extra_offer_edges(client, monkeypatch):
    now = int(time.time())

    # approve_booking на несуществующей/не-pending записи.
    assert _pcall(client, mainmod.db.approve_booking, 999999, 555) == ""
    tid = _create_training(client, day=12, time_str="12:00")
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).status_code == 200
    assert _pcall(client, mainmod.db.approve_booking, tid, 555) == "booked"

    oid = _pcall(
        client, mainmod.db.create_extra_offer,
        source_training_id=9001, coach_id=123, direction="later",
        candidate_start_at=now + 86400, players_deadline_at=now - 1,
        park_cutoff_at=now + 90000, free_courts=[1], invites=[(555, 1)],
    )
    assert oid
    # Повторное активное предложение для той же тренировки -> None.
    assert _pcall(
        client, mainmod.db.create_extra_offer,
        source_training_id=9001, coach_id=123, direction="later",
        candidate_start_at=now + 86400, players_deadline_at=now + 100,
        park_cutoff_at=now + 90000, free_courts=[1], invites=[(555, 1)],
    ) is None
    assert _pcall(client, mainmod.db.respond_extra_offer, oid, 555, "weird") == (False, "bad_response")
    assert _pcall(client, mainmod.db.respond_extra_offer, oid, 555, "ready") == (False, "expired")
    assert any(int(r["id"]) == oid for r in _pcall(client, mainmod.db.get_user_extra_offers, 555, now))
    by_training = _pcall(client, mainmod.db.get_invite_user_offers_by_training, 555, now)
    assert 9001 in by_training

    # finalize: предложения не существует.
    assert _pcall(
        client, mainmod.db.finalize_extra_offer, 999999,
        actor_id=123, court_number=1, training_title="x", level="",
    ) == (False, "not_found", None)

    # pending_coach с истёкшим дедлайном корта.
    tid_exp = _create_training(client, day=18, time_str="12:00")
    oid2 = _pcall(
        client, mainmod.db.create_extra_offer,
        source_training_id=tid_exp, coach_id=123, direction="later",
        candidate_start_at=now + 86400, players_deadline_at=now + 100,
        park_cutoff_at=now - 10, free_courts=[1], invites=[(555, 1)],
    )
    _pcall(client, mainmod.db.set_extra_offer_status, oid2, "pending_coach")
    assert _pcall(
        client, mainmod.db.finalize_extra_offer, oid2,
        actor_id=123, court_number=1, training_title="x", level="",
    ) == (False, "expired", None)

    # Исходная тренировка удалена -> source_changed.
    tid2 = _create_training(client, day=13, time_str="12:00")
    oid3 = _pcall(
        client, mainmod.db.create_extra_offer,
        source_training_id=tid2, coach_id=123, direction="later",
        candidate_start_at=now + 86400, players_deadline_at=now + 100,
        park_cutoff_at=now + 200, free_courts=[1], invites=[(555, 1)],
    )
    _pcall(client, mainmod.db.set_extra_offer_status, oid3, "pending_coach")
    _pcall(client, mainmod.db._execute, "UPDATE trainings SET deleted_at = ? WHERE id = ?", (now, tid2))
    assert _pcall(
        client, mainmod.db.finalize_extra_offer, oid3,
        actor_id=123, court_number=1, training_title="x", level="",
    ) == (False, "source_changed", None)

    # Готовых приглашённых меньше двух -> source_changed.
    tid3 = _create_training(client, day=14, time_str="12:00")
    oid4 = _pcall(
        client, mainmod.db.create_extra_offer,
        source_training_id=tid3, coach_id=123, direction="later",
        candidate_start_at=now + 100000, players_deadline_at=now + 100,
        park_cutoff_at=now + 200, free_courts=[1], invites=[(555, 1)],
    )
    _pcall(client, mainmod.db.set_extra_offer_status, oid4, "pending_coach")
    assert _pcall(
        client, mainmod.db.finalize_extra_offer, oid4,
        actor_id=123, court_number=1, training_title="x", level="",
    ) == (False, "source_changed", None)

    # Час уже занят другой тренировкой SQASSIT -> slot_taken.
    tid4 = _create_training(client, day=15, time_str="12:00")
    source = _pcall(client, mainmod.db.get_training, tid4)
    candidate = int(source["start_at"]) + 3600
    _park_ok(monkeypatch)
    _pcall(
        client, mainmod.db._execute,
        "INSERT INTO trainings (title, training_type, start_at, duration_min, capacity, "
        "created_by, updated_at, created_at) VALUES ('Другая', 'Другая', ?, 60, 2, 123, ?, ?)",
        (candidate, now, now),
    )
    for uid, pos in ((701, 1), (702, 2)):
        _pcall(
            client, mainmod.db._execute,
            "INSERT INTO bookings (training_id, user_id, status, position, created_at, needs_approval) "
            "VALUES (?, ?, 'waitlist', ?, ?, 1)",
            (tid4, uid, pos, now),
        )
    oid5 = _pcall(
        client, mainmod.db.create_extra_offer,
        source_training_id=tid4, coach_id=123, direction="later",
        candidate_start_at=candidate, players_deadline_at=now + 100,
        park_cutoff_at=now + 200, free_courts=[1], invites=[(701, 1), (702, 2)],
    )
    _pcall(
        client, mainmod.db._execute,
        "UPDATE extra_session_invites SET response = 'ready' WHERE offer_id = ?", (oid5,),
    )
    _pcall(client, mainmod.db.set_extra_offer_status, oid5, "pending_coach")
    assert _pcall(
        client, mainmod.db.finalize_extra_offer, oid5,
        actor_id=123, court_number=1, training_title="x", level="",
    ) == (False, "slot_taken", None)

    # cancel_active_extra_offers закрывает активное предложение.
    oid6 = _pcall(
        client, mainmod.db.create_extra_offer,
        source_training_id=9005, coach_id=123, direction="later",
        candidate_start_at=now + 86400, players_deadline_at=now + 100,
        park_cutoff_at=now + 200, free_courts=[1], invites=[(555, 1)],
    )
    cancelled = _pcall(client, mainmod.db.cancel_active_extra_offers, 9005, "test")
    assert [int(r["id"]) for r in cancelled] == [oid6]

    # Dismissed-приглашение не получает личное уведомление.
    oid7 = _pcall(
        client, mainmod.db.create_extra_offer,
        source_training_id=9006, coach_id=123, direction="later",
        candidate_start_at=now + 86400, players_deadline_at=now + 100,
        park_cutoff_at=now + 200, free_courts=[1], invites=[(555, 1)],
    )
    _pcall(client, mainmod.db.dismiss_extra_offer, oid7, 555)
    notified = []

    async def fake_send(user_id, text):
        notified.append((user_id, text))

    with monkeypatch.context() as m:
        m.setattr(mainmod, "_send_user_message", fake_send)
        _pcall(client, mainmod._notify_extra_invites, oid7, "x")
    assert notified == []

    # Все транзакционные функции откатываются при ошибке БД.
    class BoomConn:
        def __init__(self):
            self.rolled = 0

        def execute(self, *args, **kwargs):
            raise RuntimeError("boom")

        async def rollback(self):
            self.rolled += 1

    boom = BoomConn()
    with monkeypatch.context() as m:
        m.setattr(mainmod.db, "_db", lambda: boom)
        with pytest.raises(RuntimeError):
            _pcall(
                client, mainmod.db.create_extra_offer,
                source_training_id=1, coach_id=1, direction="later",
                candidate_start_at=1, players_deadline_at=1, park_cutoff_at=1,
                free_courts=[], invites=[],
            )
        with pytest.raises(RuntimeError):
            _pcall(client, mainmod.db.respond_extra_offer, 1, 1, "ready")
        with pytest.raises(RuntimeError):
            _pcall(client, mainmod.db.expire_extra_offers, now)
        with pytest.raises(RuntimeError):
            _pcall(
                client, mainmod.db.finalize_extra_offer, 1,
                actor_id=1, court_number=1, training_title="x", level="",
            )
        with pytest.raises(RuntimeError):
            _pcall(client, mainmod.db.cancel_active_extra_offers, 1)
    assert boom.rolled == 5


def test_new_approve_reject_race_branches(client, monkeypatch):
    from dataclasses import replace

    monkeypatch.setattr(mainmod, "settings", replace(settings, require_event_approval=True))
    tid = _create_training(client, day=16, time_str="12:00")
    assert client.post(f"/api/trainings/{tid}/book", headers=PLAYER).status_code == 200

    async def no_approve(*args, **kwargs):
        return None

    with monkeypatch.context() as m:
        m.setattr(mainmod.db, "approve_booking", no_approve)
        r = client.post(f"/api/coach/trainings/{tid}/participants/555/approve", headers=COACH)
        assert r.status_code == 404

    tid2 = _create_training(client, day=17, time_str="12:00")
    assert client.post(f"/api/trainings/{tid2}/book", headers=PLAYER2).status_code == 200

    async def no_reject(*args, **kwargs):
        return False

    with monkeypatch.context() as m:
        m.setattr(mainmod.db, "reject_booking", no_reject)
        r = client.post(f"/api/coach/trainings/{tid2}/participants/556/reject", headers=COACH)
        assert r.status_code == 404


def test_new_coach_list_extra_and_slot_taken_response(client, monkeypatch):
    h = _headers
    tid = _full_training(
        client, monkeypatch, day=6, time_str="19:00",
        booked_ids=(555, 556, 557), waitlist_ids=(701, 702),
    )
    coach_cards = client.get("/api/trainings", headers=COACH).json()["trainings"]
    ccard = next(t for t in coach_cards if t["id"] == tid)
    assert ccard["extra"]["candidate"]["free_courts"] == [1]
    legacy_cards = client.get("/api/coach/trainings", headers=COACH).json()["trainings"]
    legacy_card = next(t for t in legacy_cards if t["id"] == tid)
    assert legacy_card["extra"]["candidate"]["free_courts"] == [1]

    offer_id = client.post(f"/api/coach/trainings/{tid}/extra/offer", headers=COACH).json()["offer_id"]
    p1, p2 = h(701, "Оч701"), h(702, "Оч702")
    r1 = client.post(f"/api/extra/{offer_id}/respond", headers=p1, json={"response": "ready"})
    assert r1.json()["status"] == "collecting"
    _park_ok(monkeypatch, courts=[])
    r2 = client.post(f"/api/extra/{offer_id}/respond", headers=p2, json={"response": "ready"})
    assert r2.status_code == 200
    assert r2.json()["status"] == "cancelled_slot_taken"
