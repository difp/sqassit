"""Тесты обработчиков бота без сети Telegram.

aiogram-объекты заменяются минимальными заглушками: проверяем логику,
текст сообщений и права доступа, а не транспорт.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import EditMessageText, PinChatMessage, SendMessage

from app import bot as botmod
from app import database as db
from app.config import settings
from app.identity import animal_identity


@pytest.fixture(autouse=True)
def clear_pending_reply():
    botmod._pending_reply.clear()
    yield
    botmod._pending_reply.clear()


@pytest.fixture(autouse=True)
def notifications_on(monkeypatch):
    """Юнит-тесты бота не поднимают БД: по умолчанию уведомления разрешены."""
    async def enabled(telegram_id, category):
        return True

    monkeypatch.setattr(db, "notification_enabled", enabled)


@pytest.fixture(autouse=True)
def bot_db_stubs(monkeypatch):
    """Перехватывает запись ответов тренера и гашение уведомлений без БД."""
    calls: dict[str, list[tuple]] = {"saved": [], "expired": []}

    async def fake_add_message(from_user, to_user, text, client_id=""):
        calls["saved"].append((from_user, to_user, text))
        return len(calls["saved"])

    async def fake_expire(kind, entity_id, chat_id=None):
        calls["expired"].append((kind, entity_id, chat_id))

    monkeypatch.setattr(db, "add_message", fake_add_message)
    monkeypatch.setattr(db, "expire_event_notifications", fake_expire)
    return calls


def _message(user_id: int, text: str = "", first_name: str = "Игрок", username: str | None = None):
    answers: list[tuple[str, object]] = []
    sent: list[tuple[int, str, object]] = []

    async def answer(message, reply_markup=None):
        answers.append((message, reply_markup))

    async def send_message(chat_id, message, **kwargs):
        sent.append((chat_id, message, kwargs.get("reply_markup")))

    message = SimpleNamespace(
        from_user=SimpleNamespace(
            id=user_id, first_name=first_name, username=username
        ),
        text=text,
        bot=SimpleNamespace(send_message=send_message),
        answer=answer,
    )
    return message, answers, sent


def _callback(user_id: int, data: str):
    answers: list[tuple[object, object]] = []
    chat_answers: list[str] = []
    sent: list[tuple[int, str, object]] = []

    async def answer(message=None, show_alert=None):
        answers.append((message, show_alert))

    async def chat_answer(message, **kwargs):
        chat_answers.append(message)

    async def send_message(chat_id, message, **kwargs):
        sent.append((chat_id, message, kwargs.get("reply_markup")))

    message = SimpleNamespace(
        answer=chat_answer,
        bot=SimpleNamespace(send_message=send_message),
    )
    return SimpleNamespace(
        from_user=SimpleNamespace(id=user_id),
        data=data,
        answer=answer,
        message=message,
    ), answers, chat_answers, sent


def test_web_app_url_keeps_existing_query(monkeypatch):
    monkeypatch.setattr(
        botmod,
        "settings",
        replace(settings, webhook_base_url="https://example.test/app?x=1"),
    )
    assert botmod._web_app_url() == f"https://example.test/app?x=1&v={botmod.WEB_APP_VERSION}"


def test_web_app_url_falls_back_to_telegram(monkeypatch):
    monkeypatch.setattr(botmod, "settings", replace(settings, webhook_base_url=""))
    assert botmod._web_app_url() == "https://t.me"


def test_apply_menu_button_uses_current_web_app_url(monkeypatch):
    calls = []

    class FakeBot:
        async def set_chat_menu_button(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr(
        botmod, "settings", replace(settings, webhook_base_url="https://example.test")
    )
    asyncio.run(botmod.apply_menu_button(FakeBot()))

    assert len(calls) == 2
    button = calls[0]["menu_button"]
    assert button.web_app.url.startswith("https://example.test")
    assert f"v={botmod.WEB_APP_VERSION}" in button.web_app.url
    # Персональный override у чата владельца сбрасывается на общую кнопку.
    assert calls[1]["chat_id"] == settings.coach_telegram_id
    assert calls[1]["menu_button"].type == "default"


def test_apply_menu_button_does_not_break_startup(monkeypatch):
    class FailingBot:
        async def set_chat_menu_button(self, **kwargs):
            raise RuntimeError("Telegram недоступен")

    monkeypatch.setattr(
        botmod, "settings", replace(settings, webhook_base_url="https://example.test")
    )
    # Ошибка кнопки меню не должна валить lifespan.
    asyncio.run(botmod.apply_menu_button(FailingBot()))


def test_pending_reply_filter_removes_expired(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(botmod.time, "time", lambda: now[0])
    botmod._pending_reply[123] = (555, 1100.0)
    message = SimpleNamespace(from_user=SimpleNamespace(id=123))

    assert asyncio.run(botmod.PendingReplyFilter()(message)) is True
    now[0] = 1200.0
    assert asyncio.run(botmod.PendingReplyFilter()(message)) is False
    assert 123 not in botmod._pending_reply


def test_cmd_start_escapes_name_and_hides_id(monkeypatch):
    calls = {}

    async def fake_is_coach_id(telegram_id):
        return False

    async def fake_upsert_user(**kwargs):
        calls["user"] = kwargs

    monkeypatch.setattr(db, "is_coach_id", fake_is_coach_id)
    monkeypatch.setattr(db, "upsert_user", fake_upsert_user)
    monkeypatch.setattr(
        botmod,
        "settings",
        replace(settings, webhook_base_url="https://example.test"),
    )

    message, answers, _ = _message(
        1001, first_name="<Иван>", username="ivan"
    )
    message.bot = None
    asyncio.run(botmod.cmd_start(message))

    text, markup = answers[0]
    assert "&lt;Иван&gt;" in text
    assert "<Иван>" not in text
    assert "1001" not in text
    assert markup.inline_keyboard[0][0].web_app.url.endswith(f"?v={botmod.WEB_APP_VERSION}")
    assert calls["user"]["telegram_id"] == 1001


def test_cb_reply_rejects_non_coach(monkeypatch):
    async def fake_is_coach_id(telegram_id):
        return False

    monkeypatch.setattr(db, "is_coach_id", fake_is_coach_id)
    callback, answers, chat_answers, _ = _callback(555, "reply:777")
    asyncio.run(botmod.cb_reply(callback))

    assert answers == [("Недоступно", True)]
    assert chat_answers == []
    assert not botmod._pending_reply


def test_cb_reply_arms_pending_reply_for_coach(monkeypatch):
    async def fake_is_coach_id(telegram_id):
        return True

    monkeypatch.setattr(db, "is_coach_id", fake_is_coach_id)
    callback, answers, chat_answers, _ = _callback(123, "reply:555")
    asyncio.run(botmod.cb_reply(callback))

    assert answers == [(None, None)]
    assert chat_answers and "Напишите ответ" in chat_answers[0]
    target, expires_at = botmod._pending_reply[123]
    assert target == 555
    assert expires_at > time.time()


def test_coach_reply_text_sends_escaped_message(bot_db_stubs):
    botmod._pending_reply[123] = (555, time.time() + 600)
    message, answers, sent = _message(123, text="<b>ответ</b>")

    asyncio.run(botmod.coach_reply_text(message))

    assert sent[0][0] == 555
    assert "&lt;b&gt;ответ&lt;/b&gt;" in sent[0][1]
    assert "<b>ответ</b>" not in sent[0][1]
    assert "555" not in sent[0][1]
    assert answers == [("✅ Отправлено", None)]
    assert 123 not in botmod._pending_reply
    assert bot_db_stubs["saved"] == [(123, 555, "<b>ответ</b>")]
    # delete_at больше не используется как отметка прочтения: уведомление
    # игрока удалится по обычному таймеру, а не сразу после ответа.
    assert bot_db_stubs["expired"] == []


def test_coach_reply_text_rejects_empty_text(bot_db_stubs):
    botmod._pending_reply[123] = (555, time.time() + 600)
    message, answers, sent = _message(123, text="   ")

    asyncio.run(botmod.coach_reply_text(message))

    assert answers == [("Пустой ответ не отправлен.", None)]
    assert sent == []
    assert bot_db_stubs["saved"] == []


def test_coach_reply_text_ignores_message_without_author():
    message = SimpleNamespace(from_user=None)

    asyncio.run(botmod.coach_reply_text(message))


def test_coach_reply_text_cancel_and_expired():
    botmod._pending_reply[123] = (555, time.time() + 600)
    message, answers, sent = _message(123, text="/cancel")
    asyncio.run(botmod.coach_reply_text(message))
    assert answers == [("Отменено", None)]
    assert sent == []

    botmod._pending_reply[123] = (555, time.time() - 1)
    message, answers, sent = _message(123, text="поздно")
    asyncio.run(botmod.coach_reply_text(message))
    assert "истекло" in answers[0][0]
    assert sent == []


def test_cmd_inbox_empty_and_forbidden(monkeypatch):
    async def fake_is_coach_id(telegram_id):
        return False

    async def fake_list_inbox(coach_id, limit):
        return []

    monkeypatch.setattr(db, "is_coach_id", fake_is_coach_id)
    monkeypatch.setattr(db, "list_inbox", fake_list_inbox)

    message, answers, _ = _message(555)
    asyncio.run(botmod.cmd_inbox(message))
    assert answers == []  # обычный игрок не получает inbox

    message, answers, _ = _message(123)
    asyncio.run(botmod.cmd_inbox(message))
    assert answers and "Входящих сообщений нет" in answers[0][0]


def test_cmd_inbox_renders_reply_button_for_animal(monkeypatch):
    async def fake_is_coach_id(telegram_id):
        return True

    async def fake_list_inbox(coach_id, limit):
        return [{
            "from_user": 555,
            "sender_name": "Иван",
            "display_mode": "animal",
            "text": "Привет <b>",
        }]

    monkeypatch.setattr(db, "is_coach_id", fake_is_coach_id)
    monkeypatch.setattr(db, "list_inbox", fake_list_inbox)

    message, answers, _ = _message(123)
    asyncio.run(botmod.cmd_inbox(message))

    text, markup = answers[0]
    assert animal_identity(555)["name"] in text
    assert "Иван" not in text
    assert "&lt;b&gt;" in text
    assert markup.inline_keyboard[0][0].callback_data == "reply:555"


def test_cb_apply_rejects_non_manager(monkeypatch):
    async def fake_is_manager_id(telegram_id):
        return False

    async def fake_get_application(telegram_id):
        raise AssertionError("заявка не должна читаться")

    monkeypatch.setattr(db, "is_manager_id", fake_is_manager_id)
    monkeypatch.setattr(db, "get_application", fake_get_application)
    callback, answers, _, _ = _callback(555, "apply:ok:888")
    asyncio.run(botmod.cb_apply(callback))

    assert answers == [("Недоступно", True)]


def test_cb_apply_approves_and_notifies(monkeypatch):
    async def fake_is_manager_id(telegram_id):
        return True

    async def fake_get_application(telegram_id):
        return {"telegram_id": telegram_id, "status": "pending"}

    async def fake_add_coach(telegram_id, added_by):
        return True

    async def fake_decide_application(telegram_id, status, decided_by):
        assert status == "approved"
        assert decided_by == 123

    monkeypatch.setattr(db, "is_manager_id", fake_is_manager_id)
    monkeypatch.setattr(db, "get_application", fake_get_application)
    monkeypatch.setattr(db, "add_coach", fake_add_coach)
    monkeypatch.setattr(db, "decide_application", fake_decide_application)

    callback, answers, chat_answers, sent = _callback(123, "apply:ok:888")
    asyncio.run(botmod.cb_apply(callback))

    assert answers == [("Одобрено", None)]
    assert "одобрена" in chat_answers[0]
    assert sent[0][0] == 888
    assert "одобрена" in sent[0][1]


def test_cb_apply_rejects_already_decided(monkeypatch):
    async def fake_is_manager_id(telegram_id):
        return True

    async def fake_get_application(telegram_id):
        return {"telegram_id": telegram_id, "status": "approved"}

    monkeypatch.setattr(db, "is_manager_id", fake_is_manager_id)
    monkeypatch.setattr(db, "get_application", fake_get_application)
    callback, answers, chat_answers, _ = _callback(123, "apply:no:888")
    asyncio.run(botmod.cb_apply(callback))

    assert answers == [("Заявка уже рассмотрена", True)]
    assert chat_answers == []


def test_cb_apply_ignores_malformed_data(monkeypatch):
    async def fake_is_manager_id(telegram_id):
        return True

    monkeypatch.setattr(db, "is_manager_id", fake_is_manager_id)
    callback, answers, _, _ = _callback(123, "apply:ok")
    asyncio.run(botmod.cb_apply(callback))
    assert answers == [(None, None)]

    callback, answers, _, _ = _callback(123, "apply:foo:888")
    asyncio.run(botmod.cb_apply(callback))
    assert answers == [(None, None)]


def test_fallback_opens_web_app(monkeypatch):
    monkeypatch.setattr(
        botmod,
        "settings",
        replace(settings, webhook_base_url="https://example.test"),
    )
    message, answers, _ = _message(555)
    asyncio.run(botmod.fallback(message))
    text, markup = answers[0]
    assert "Открой приложение" in text
    assert markup.inline_keyboard[0][0].web_app.url.endswith(f"?v={botmod.WEB_APP_VERSION}")


def test_cache_avatar_uses_largest_photo(monkeypatch):
    stored = {}

    async def fake_set_avatar(user_id, file_id):
        stored[user_id] = file_id

    class FakeBot:
        async def get_user_profile_photos(self, user_id, limit=1):
            return SimpleNamespace(
                total_count=1,
                photos=[[SimpleNamespace(file_id="small"), SimpleNamespace(file_id="big")]],
            )

    monkeypatch.setattr(db, "set_user_avatar", fake_set_avatar)
    assert asyncio.run(botmod._cache_avatar(FakeBot(), 555)) is True
    assert stored == {555: "big"}


def test_cache_avatar_swallows_telegram_errors():
    """Аватарка — не критичная операция: сбой Telegram не должен ломать старт."""
    class BrokenBot:
        async def get_user_profile_photos(self, user_id, limit=1):
            raise RuntimeError("telegram")

    assert asyncio.run(botmod._cache_avatar(BrokenBot(), 555)) is False


def test_send_training_reminder_counts_only_delivered(monkeypatch):
    async def fake_targets(training_id):
        return [{"telegram_id": 1}, {"telegram_id": 2}]

    class FakeBot:
        def __init__(self):
            self.sent = []

        async def send_message(self, telegram_id, text):
            if telegram_id == 2:
                raise RuntimeError("telegram down")
            self.sent.append(telegram_id)

    async def fake_mark(training_id, user_id):
        pass

    monkeypatch.setattr(db, "notification_targets", fake_targets)
    monkeypatch.setattr(db, "mark_reminder_delivered", fake_mark)
    bot = FakeBot()
    training = {
        "id": 1,
        "start_at": int(time.time()) + 3600,
        "training_type": "Тренировка",
        "capacity": 4,
    }
    delivered, total = asyncio.run(botmod.send_training_reminder(bot, training))
    assert delivered == 1
    assert total == 2


def test_pending_reply_filter_missing_user_and_missing_entry():
    assert asyncio.run(botmod.PendingReplyFilter()(SimpleNamespace(from_user=None))) is False
    message = SimpleNamespace(from_user=SimpleNamespace(id=123))
    assert asyncio.run(botmod.PendingReplyFilter()(message)) is False


def test_cmd_start_missing_user_and_avatar_path(monkeypatch):
    message, answers, _ = _message(123)
    message.from_user = None
    asyncio.run(botmod.cmd_start(message))
    assert answers == []

    cached = []

    async def fake_upsert(**kwargs):
        return None

    async def fake_cache(bot, user_id):
        cached.append(user_id)

    async def fake_is_coach_id(_id):
        return False

    monkeypatch.setattr(db, "upsert_user", fake_upsert)
    monkeypatch.setattr(db, "is_coach_id", fake_is_coach_id)
    monkeypatch.setattr(botmod, "_cache_avatar", fake_cache)
    message, answers, _ = _message(1002, first_name="Имя")
    message.bot = SimpleNamespace()
    asyncio.run(botmod.cmd_start(message))
    assert cached == [1002]
    assert answers and "Имя" in answers[0][0]


def test_cmd_start_handles_exception(monkeypatch):
    async def fake_upsert(**kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "upsert_user", fake_upsert)
    message, answers, _ = _message(1003)
    asyncio.run(botmod.cmd_start(message))
    assert answers == []


def test_cb_reply_without_message_and_malformed_data(monkeypatch):
    async def fake_is_coach_id(telegram_id):
        return True

    monkeypatch.setattr(db, "is_coach_id", fake_is_coach_id)
    callback, answers, _, _ = _callback(123, "reply:555")
    callback.message = None
    asyncio.run(botmod.cb_reply(callback))
    assert answers == [(None, None)]
    assert 123 in botmod._pending_reply

    botmod._pending_reply.clear()
    callback, answers, _, _ = _callback(123, "reply:")
    asyncio.run(botmod.cb_reply(callback))
    assert answers == []


def test_coach_reply_text_without_pending_bot_or_delivery():
    message, answers, sent = _message(123, text="просто текст")
    asyncio.run(botmod.coach_reply_text(message))
    assert answers == [] and sent == []

    botmod._pending_reply[123] = (555, time.time() + 600)
    message, answers, sent = _message(123, text="ответ")
    message.bot = None
    asyncio.run(botmod.coach_reply_text(message))
    assert answers == [] and sent == []

    class FailingBot:
        async def send_message(self, *args, **kwargs):
            raise RuntimeError("telegram down")

    botmod._pending_reply[123] = (555, time.time() + 600)
    message, answers, _ = _message(123, text="ответ")
    message.bot = FailingBot()
    asyncio.run(botmod.coach_reply_text(message))
    assert "Не удалось отправить" in answers[-1][0]


def test_cmd_inbox_handles_db_error(monkeypatch):
    async def fake_is_coach_id(telegram_id):
        return True

    async def fake_list_inbox(coach_id, limit):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "is_coach_id", fake_is_coach_id)
    monkeypatch.setattr(db, "list_inbox", fake_list_inbox)
    message, answers, _ = _message(123)
    asyncio.run(botmod.cmd_inbox(message))
    assert answers == []


def test_cb_apply_chat_missing_reject_and_error(monkeypatch):
    async def fake_is_manager_id(telegram_id):
        return True

    async def fake_get_application(telegram_id):
        return {"telegram_id": telegram_id, "status": "pending"}

    async def fake_decide(telegram_id, status, decided_by):
        return None

    monkeypatch.setattr(db, "is_manager_id", fake_is_manager_id)
    monkeypatch.setattr(db, "get_application", fake_get_application)
    monkeypatch.setattr(db, "decide_application", fake_decide)

    callback, answers, _, _ = _callback(123, "apply:no:888")
    callback.message = None
    asyncio.run(botmod.cb_apply(callback))
    assert answers == [("Сообщение недоступно", True)]

    callback, answers, chat_answers, sent = _callback(123, "apply:no:888")
    asyncio.run(botmod.cb_apply(callback))
    assert answers == [("Отклонено", None)]
    assert "отклонена" in chat_answers[0]
    assert sent[0][0] == 888

    callback, answers, _, _ = _callback(123, "apply:ok:not-an-id")
    asyncio.run(botmod.cb_apply(callback))
    assert answers == []


def test_fallback_handles_exception():
    message, answers, _ = _message(555)

    async def failing_answer(*args, **kwargs):
        raise RuntimeError("telegram down")

    message.answer = failing_answer
    asyncio.run(botmod.fallback(message))
    assert answers == []


def test_reminder_loop_marks_due_and_cancels(monkeypatch):
    training = {"id": 7}
    marked = []

    async def fake_due(now):
        return [training]

    async def fake_send(bot, row):
        return 1, 1

    async def fake_mark(training_id):
        marked.append(training_id)

    async def fake_sleep(seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(db, "trainings_due_for_reminder", fake_due)
    monkeypatch.setattr(botmod, "send_training_reminder", fake_send)
    monkeypatch.setattr(db, "mark_reminder_sent", fake_mark)
    monkeypatch.setattr(botmod.asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(botmod.reminder_loop(None))
    assert marked == [7]


def test_reminder_loop_survives_error(monkeypatch):
    async def fake_due(now):
        raise RuntimeError("db down")

    async def fake_sleep(seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(db, "trainings_due_for_reminder", fake_due)
    monkeypatch.setattr(botmod.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(botmod.reminder_loop(None))


def test_polling_context_starts_and_stops(monkeypatch):
    started = asyncio.Event()

    class FakeDP:
        async def start_polling(self, bot, handle_signals=False):
            started.set()
            await asyncio.Event().wait()

    async def scenario():
        async with botmod.polling_context(None, FakeDP()):
            await started.wait()

    asyncio.run(scenario())


def test_polling_context_restarts_after_error(monkeypatch):
    calls = [0]

    class FakeDP:
        async def start_polling(self, bot, handle_signals=False):
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("network")
            await asyncio.Event().wait()

    async def fake_wait_for(awaitable, timeout):
        awaitable.close()

    monkeypatch.setattr(botmod.asyncio, "wait_for", fake_wait_for)
    async def scenario():
        async with botmod.polling_context(None, FakeDP()):
            while calls[0] < 2:
                await asyncio.sleep(0)

    asyncio.run(scenario())
    assert calls[0] >= 2


def test_reminder_loop_cancelled_while_checking(monkeypatch):
    async def fake_due(now):
        raise asyncio.CancelledError

    monkeypatch.setattr(db, "trainings_due_for_reminder", fake_due)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(botmod.reminder_loop(None))


def _callback_with_message(user_id, data):
    callback, answers, chat_answers, _ = _callback(user_id, data)
    edits = []

    async def answer(text, reply_markup=None):
        chat_answers.append(text)

    async def edit_text(text, reply_markup=None):
        edits.append((text, reply_markup))

    callback.message = SimpleNamespace(answer=answer, edit_text=edit_text)
    return callback, answers, chat_answers, edits























def test_coach_reply_respects_message_notifications(monkeypatch, bot_db_stubs):
    async def disabled(telegram_id, category):
        assert category == "messages"
        return False

    monkeypatch.setattr(db, "notification_enabled", disabled)
    botmod._pending_reply[123] = (555, time.time() + 600)
    message, answers, sent = _message(123, text="ответ")

    asyncio.run(botmod.coach_reply_text(message))

    assert sent == []
    assert answers == [("У игрока отключены уведомления о сообщениях.", None)]
    # Сообщение всё равно остаётся в переписке — уведомления лишь про пуш.
    assert bot_db_stubs["saved"] == [(123, 555, "ответ")]


def test_rules_text_matches_product_copy():
    assert "Правила SQASSIT" in botmod.RULES_TEXT
    assert "минимум за 4,5 часа" in botmod.RULES_TEXT
    assert "достоверные данные" in botmod.RULES_TEXT
    assert "Правила могут обновляться." in botmod.RULES_TEXT


def test_ensure_rules_message_creates_edits_and_pins(monkeypatch):
    state = {"record": None, "saved": [], "sent": 0, "edited": 0, "pinned": 0}

    async def fake_get(kind, entity_id, chat_id, user_id):
        assert (kind, entity_id, chat_id, user_id) == ("rules", 0, 123, 0)
        return state["record"]

    async def fake_save(kind, entity_id, chat_id, user_id, message_id, text):
        state["saved"].append((kind, entity_id, chat_id, user_id, message_id, text))
        state["record"] = {"message_id": message_id, "text": text}

    class RulesBot:
        async def send_message(self, chat_id, text):
            state["sent"] += 1
            return SimpleNamespace(message_id=77)

        async def edit_message_text(self, **kwargs):
            state["edited"] += 1

        async def pin_chat_message(self, **kwargs):
            state["pinned"] += 1

    monkeypatch.setattr(db, "get_event_notification", fake_get)
    monkeypatch.setattr(db, "save_event_notification", fake_save)
    bot = RulesBot()
    asyncio.run(botmod.ensure_rules_message(bot, 123))
    assert state["sent"] == 1
    assert state["edited"] == 0
    assert state["pinned"] == 1
    assert state["saved"][0][4] == 77

    # Повторный вызов обновляет существующее сообщение и снова закрепляет его.
    state["record"] = {"message_id": 77, "text": "old"}
    asyncio.run(botmod.ensure_rules_message(bot, 123))
    assert state["sent"] == 1
    assert state["edited"] == 1
    assert state["pinned"] == 2

    # Режим обновления не создаёт новое сообщение и не уведомляет игрока.
    state["record"] = None
    asyncio.run(
        botmod.ensure_rules_message(bot, 123, create_if_missing=False)
    )
    assert state["sent"] == 1


def test_ensure_rules_message_recovers_from_missing_message(monkeypatch):
    state = {"record": {"message_id": 55, "text": "old"}, "sent": 0, "edited": 0}

    async def fake_get(*args):
        return state["record"]

    async def fake_save(*args):
        return None

    class RulesBot:
        async def send_message(self, chat_id, text):
            state["sent"] += 1
            return SimpleNamespace(message_id=88)

        async def edit_message_text(self, **kwargs):
            state["edited"] += 1
            raise TelegramBadRequest(method=EditMessageText(chat_id=123, message_id=55, text="x"), message="message to edit not found")

        async def pin_chat_message(self, **kwargs):
            return None

    monkeypatch.setattr(db, "get_event_notification", fake_get)
    monkeypatch.setattr(db, "save_event_notification", fake_save)
    asyncio.run(botmod.ensure_rules_message(RulesBot(), 123, create_if_missing=False))
    assert state["edited"] == 1
    assert state["sent"] == 1

    # Если Telegram вернул сообщение без message_id — молча выходим.
    class NoIdBot:
        async def send_message(self, chat_id, text):
            return SimpleNamespace(message_id=0)

    state["record"] = None
    asyncio.run(botmod.ensure_rules_message(NoIdBot(), 123))

    async def broken_get(*args):
        raise RuntimeError("db")

    monkeypatch.setattr(db, "get_event_notification", broken_get)
    asyncio.run(botmod.ensure_rules_message(RulesBot(), 123))


@pytest.mark.parametrize("create_if_missing", [True, False])
def test_rules_recover_missing_pinned_message(monkeypatch, create_if_missing):
    state = {"record": {"message_id": 55, "text": botmod.RULES_TEXT}, "sent": 0, "pins": []}

    async def get(*args):
        return state["record"]

    async def save(*args):
        state["record"] = {"message_id": args[4], "text": args[5]}

    class Bot:
        async def send_message(self, chat_id, text):
            state["sent"] += 1
            return SimpleNamespace(message_id=88)

        async def pin_chat_message(self, **kwargs):
            state["pins"].append(kwargs["message_id"])
            if kwargs["message_id"] == 55:
                raise TelegramBadRequest(method=PinChatMessage(chat_id=123, message_id=55), message="message to pin not found")

    monkeypatch.setattr(db, "get_event_notification", get)
    monkeypatch.setattr(db, "save_event_notification", save)
    asyncio.run(botmod.ensure_rules_message(Bot(), 123, create_if_missing=create_if_missing))
    assert state["sent"] == 1
    assert state["pins"] == [55, 88]
    assert state["record"]["message_id"] == 88


def test_rules_replacement_pin_blocked_is_quiet(monkeypatch, caplog):
    """Повторная попытка закрепить правила упала в Forbidden — молча выходим."""
    import logging

    caplog.set_level(logging.INFO, logger="app.bot")
    sent = []

    async def get(*args):
        return {"message_id": 55, "text": botmod.RULES_TEXT}

    async def save(*args):
        return None

    class Bot:
        async def send_message(self, *args):
            sent.append(args)
            return SimpleNamespace(message_id=88)

        async def pin_chat_message(self, **kwargs):
            if kwargs["message_id"] == 55:
                raise TelegramBadRequest(
                    method=PinChatMessage(chat_id=123, message_id=55),
                    message="message to pin not found",
                )
            raise TelegramForbiddenError(
                method=PinChatMessage(chat_id=123, message_id=88),
                message="Forbidden: bot was blocked by the user",
            )

    monkeypatch.setattr(db, "get_event_notification", get)
    monkeypatch.setattr(db, "save_event_notification", save)
    asyncio.run(botmod.ensure_rules_message(Bot(), 123))
    assert len(sent) == 1
    assert "Traceback" not in caplog.text


def test_rules_pin_peer_id_invalid_is_quiet(monkeypatch, caplog):
    """Чат недоступен: pin отвечает PEER_ID_INVALID — без traceback."""
    import logging

    caplog.set_level(logging.INFO, logger="app.bot")

    async def get(*args):
        return {"message_id": 55, "text": botmod.RULES_TEXT}

    async def save(*args):
        return None

    class Bot:
        async def pin_chat_message(self, **kwargs):
            raise TelegramBadRequest(
                method=PinChatMessage(chat_id=123, message_id=55),
                message="Bad Request: PEER_ID_INVALID",
            )

    monkeypatch.setattr(db, "get_event_notification", get)
    monkeypatch.setattr(db, "save_event_notification", save)
    asyncio.run(botmod.ensure_rules_message(Bot(), 123))
    assert "чат недоступен" in caplog.text
    assert "Traceback" not in caplog.text


def test_rules_edit_peer_id_invalid_is_quiet(monkeypatch, caplog):
    """Редактирование правил в недоступном чате не печатает traceback."""
    import logging

    caplog.set_level(logging.INFO, logger="app.bot")

    async def get(*args):
        return {"message_id": 55, "text": "old"}

    class Bot:
        async def edit_message_text(self, **kwargs):
            raise TelegramBadRequest(
                method=EditMessageText(chat_id=123, message_id=55, text="x"),
                message="Bad Request: PEER_ID_INVALID",
            )

    monkeypatch.setattr(db, "get_event_notification", get)
    asyncio.run(botmod.ensure_rules_message(Bot(), 123))
    assert "чат недоступен" in caplog.text
    assert "Traceback" not in caplog.text


def test_rules_replacement_pin_peer_id_invalid_is_quiet(monkeypatch, caplog):
    """Повторное закрепление в недоступном чате не печатает traceback."""
    import logging

    caplog.set_level(logging.INFO, logger="app.bot")

    async def get(*args):
        return {"message_id": 55, "text": botmod.RULES_TEXT}

    async def save(*args):
        return None

    class Bot:
        async def send_message(self, *args):
            return SimpleNamespace(message_id=88)

        async def pin_chat_message(self, **kwargs):
            if kwargs["message_id"] == 55:
                raise TelegramBadRequest(
                    method=PinChatMessage(chat_id=123, message_id=55),
                    message="message to pin not found",
                )
            raise TelegramBadRequest(
                method=PinChatMessage(chat_id=123, message_id=88),
                message="Bad Request: PEER_ID_INVALID",
            )

    monkeypatch.setattr(db, "get_event_notification", get)
    monkeypatch.setattr(db, "save_event_notification", save)
    asyncio.run(botmod.ensure_rules_message(Bot(), 123))
    assert "чат недоступен" in caplog.text
    assert "Traceback" not in caplog.text


def test_rules_send_peer_id_invalid_is_quiet(monkeypatch, caplog):
    """Отправка в недоступный чат не должна печатать traceback."""
    import logging

    caplog.set_level(logging.INFO, logger="app.bot")

    async def get(*args):
        return None

    class Bot:
        async def send_message(self, *args):
            raise TelegramBadRequest(
                method=SendMessage(chat_id=123, text="x"),
                message="Bad Request: PEER_ID_INVALID",
            )

    monkeypatch.setattr(db, "get_event_notification", get)
    asyncio.run(botmod.ensure_rules_message(Bot(), 123))
    assert "чат недоступен" in caplog.text
    assert "Traceback" not in caplog.text


def test_rules_unexpected_bad_request_logs_without_traceback(monkeypatch, caplog):
    """Bad Request, не связанный с отсутствующим чатом, логируется как info."""
    import logging

    caplog.set_level(logging.INFO, logger="app.bot")

    async def get(*args):
        return None

    class Bot:
        async def send_message(self, *args):
            raise TelegramBadRequest(
                method=SendMessage(chat_id=123, text="x"),
                message="Bad Request: chat is deactivated",
            )

    monkeypatch.setattr(db, "get_event_notification", get)
    asyncio.run(botmod.ensure_rules_message(Bot(), 123))
    assert "Правила не отправлены" in caplog.text
    assert "chat is deactivated" in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize("failure", [TimeoutError("timeout"), TelegramBadRequest(method=PinChatMessage(chat_id=123, message_id=55), message="not enough rights")])
def test_rules_edit_failure_does_not_create_duplicate(monkeypatch, failure):
    saved = []
    async def get(*args):
        return {"message_id": 55, "text": "old"}
    async def save(*args):
        saved.append(args)
    class Bot:
        async def edit_message_text(self, **kwargs):
            raise failure
        async def send_message(self, *args):
            pytest.fail("must not send duplicate")
    monkeypatch.setattr(db, "get_event_notification", get)
    monkeypatch.setattr(db, "save_event_notification", save)
    asyncio.run(botmod.ensure_rules_message(Bot(), 123))
    assert saved == []


@pytest.mark.parametrize("replacement_id", [0, 88])
def test_rules_replacement_failure_is_bounded(monkeypatch, replacement_id):
    state = {"saved": [], "sent": 0, "pins": []}
    async def get(*args):
        return {"message_id": 55, "text": botmod.RULES_TEXT}
    async def save(*args):
        state["saved"].append(args[4])
    class Bot:
        async def send_message(self, *args):
            state["sent"] += 1
            return SimpleNamespace(message_id=replacement_id)
        async def pin_chat_message(self, **kwargs):
            state["pins"].append(kwargs["message_id"])
            raise TelegramBadRequest(method=PinChatMessage(chat_id=123, message_id=kwargs["message_id"]), message="message to pin not found")
    monkeypatch.setattr(db, "get_event_notification", get)
    monkeypatch.setattr(db, "save_event_notification", save)
    asyncio.run(botmod.ensure_rules_message(Bot(), 123))
    assert state["sent"] == 1
    assert state["pins"] == ([55, 88] if replacement_id else [55])
    assert state["saved"] == ([55, 88] if replacement_id else [55])


def test_rules_new_message_pin_failure_does_not_send_twice(monkeypatch):
    sent = []
    async def get(*args):
        return None
    async def save(*args):
        pass
    class Bot:
        async def send_message(self, *args):
            sent.append(args)
            return SimpleNamespace(message_id=88)
        async def pin_chat_message(self, **kwargs):
            raise TelegramBadRequest(method=PinChatMessage(chat_id=123, message_id=88), message="message to pin not found")
    monkeypatch.setattr(db, "get_event_notification", get)
    monkeypatch.setattr(db, "save_event_notification", save)
    asyncio.run(botmod.ensure_rules_message(Bot(), 123))
    assert len(sent) == 1


def test_ensure_rules_for_all_iterates_users(monkeypatch):
    sent = []

    async def fake_users():
        return [{"telegram_id": 1}, {"telegram_id": 2}]

    async def fake_rule(bot, chat_id, *, create_if_missing=True):
        sent.append((chat_id, create_if_missing))

    monkeypatch.setattr(db, "list_all_users", fake_users)
    monkeypatch.setattr(botmod, "ensure_rules_message", fake_rule)
    asyncio.run(botmod.ensure_rules_for_all(SimpleNamespace()))

    assert sent == [(1, False), (2, False)]


def test_ensure_rules_message_not_modified_and_pin_failure(monkeypatch):
    state = {"sent": 0, "pinned": 0}

    async def fake_get(*args):
        return {"message_id": 55, "text": "old"}

    async def fake_save(*args):
        return None

    class RulesBot:
        async def send_message(self, chat_id, text):
            state["sent"] += 1
            return SimpleNamespace(message_id=99)

        async def edit_message_text(self, **kwargs):
            raise RuntimeError("message is not modified")

        async def pin_chat_message(self, **kwargs):
            state["pinned"] += 1
            raise RuntimeError("cannot pin")

    monkeypatch.setattr(db, "get_event_notification", fake_get)
    monkeypatch.setattr(db, "save_event_notification", fake_save)
    asyncio.run(botmod.ensure_rules_message(RulesBot(), 123))
    assert state["sent"] == 0
    assert state["pinned"] == 1


def test_ensure_rules_for_all_handles_db_error(monkeypatch):
    async def broken_users():
        raise RuntimeError("db")

    monkeypatch.setattr(db, "list_all_users", broken_users)
    asyncio.run(botmod.ensure_rules_for_all(SimpleNamespace()))


def test_ensure_rules_message_quiet_when_bot_blocked(monkeypatch, caplog):
    """Блокировка бота — штатная ситуация, без Traceback в логах."""
    import logging

    caplog.set_level(logging.INFO, logger="app.bot")

    async def save(*args):
        return None

    monkeypatch.setattr(db, "save_event_notification", save)

    async def old_record(*args):
        return {"message_id": 55, "text": "old"}

    monkeypatch.setattr(db, "get_event_notification", old_record)

    class EditBlocked:
        async def edit_message_text(self, **kwargs):
            raise TelegramForbiddenError(
                method=EditMessageText(chat_id=123, message_id=55, text="x"),
                message="Forbidden: bot was blocked by the user",
            )

    asyncio.run(botmod.ensure_rules_message(EditBlocked(), 123))
    assert "бот заблокирован" in caplog.text or "bot was blocked" in caplog.text
    assert "Traceback" not in caplog.text

    caplog.clear()

    async def no_record(*args):
        return None

    monkeypatch.setattr(db, "get_event_notification", no_record)

    class SendBlocked:
        async def send_message(self, *args):
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=123, text="x"),
                message="Forbidden: bot was blocked by the user",
            )

    asyncio.run(botmod.ensure_rules_message(SendBlocked(), 123))
    assert "бот заблокирован" in caplog.text
    assert "Traceback" not in caplog.text

    caplog.clear()

    async def current_record(*args):
        return {"message_id": 55, "text": botmod.RULES_TEXT}

    monkeypatch.setattr(db, "get_event_notification", current_record)

    class PinBlocked:
        async def pin_chat_message(self, **kwargs):
            raise TelegramForbiddenError(
                method=PinChatMessage(chat_id=123, message_id=55),
                message="Forbidden: bot was blocked by the user",
            )

    asyncio.run(botmod.ensure_rules_message(PinBlocked(), 123))
    assert "Traceback" not in caplog.text

    caplog.clear()

    async def no_record_again(*args):
        return None

    monkeypatch.setattr(db, "get_event_notification", no_record_again)

    class ChatGone:
        async def send_message(self, *args):
            raise TelegramBadRequest(
                method=SendMessage(chat_id=123, text="x"),
                message="Bad Request: chat not found",
            )

    asyncio.run(botmod.ensure_rules_message(ChatGone(), 123))
    assert "чат не найден" in caplog.text
    assert "Traceback" not in caplog.text


def test_phone_contact_and_command(monkeypatch):
    saved = []

    async def fake_set_phone(user_id, phone):
        saved.append((user_id, phone))

    monkeypatch.setattr(db, "set_user_phone", fake_set_phone)
    message, answers, _ = _message(555, text="/phone")
    asyncio.run(botmod.cmd_phone(message))
    assert "телефон" in answers[0][0].lower()
    assert answers[0][1] is not None

    async def fake_send(chat_id, text, **kwargs):
        return None

    message, answers, _ = _message(555)
    message.contact = SimpleNamespace(user_id=555, phone_number="+7 999 123-45-67")
    message.answer = lambda text, **kwargs: _append_answer(answers, text, kwargs)
    asyncio.run(botmod.handle_contact(message))
    assert saved == [(555, "+79991234567")]
    assert answers


async def _append_answer(answers, text, kwargs=None):
    answers.append((text, kwargs.get("reply_markup") if kwargs else None))


def test_phone_contact_wrong_user_invalid_and_error(monkeypatch):
    async def fake_set_phone(user_id, phone):
        raise AssertionError("not called")

    monkeypatch.setattr(db, "set_user_phone", fake_set_phone)
    message, answers, _ = _message(555)
    message.contact = SimpleNamespace(user_id=556, phone_number="+79991234567")

    async def answer(text, **kwargs):
        answers.append((text, kwargs.get("reply_markup")))

    message.answer = answer
    asyncio.run(botmod.handle_contact(message))
    assert "своим" in answers[-1][0]

    message, answers, _ = _message(555)
    message.contact = SimpleNamespace(user_id=555, phone_number="123")
    message.answer = answer
    asyncio.run(botmod.handle_contact(message))
    assert "распознать" in answers[-1][0]

    message, answers, _ = _message(555)
    message.contact = None
    message.answer = answer
    asyncio.run(botmod.handle_contact(message))

    class BrokenAnswer:
        async def answer(self, *args, **kwargs):
            raise RuntimeError("telegram")

    broken = SimpleNamespace(
        from_user=SimpleNamespace(id=555),
        contact=SimpleNamespace(user_id=555, phone_number="+79991234567"),
        answer=BrokenAnswer().answer,
    )

    async def ok_set_phone(user_id, phone):
        return None

    monkeypatch.setattr(db, "set_user_phone", ok_set_phone)
    asyncio.run(botmod.handle_contact(broken))


def test_cmd_phone_handles_error():
    class BrokenMessage:
        async def answer(self, *args, **kwargs):
            raise RuntimeError("telegram")

    asyncio.run(botmod.cmd_phone(BrokenMessage()))


def test_cmd_start_prompts_for_phone(monkeypatch):
    async def fake_is_coach_id(_id):
        return False

    async def fake_upsert(**kwargs):
        return None

    async def fake_get_user(_id):
        return {"phone": ""}

    async def fake_cache(*args):
        return None

    monkeypatch.setattr(db, "is_coach_id", fake_is_coach_id)
    monkeypatch.setattr(db, "upsert_user", fake_upsert)
    monkeypatch.setattr(db, "get_user", fake_get_user)
    monkeypatch.setattr(botmod, "_cache_avatar", fake_cache)
    monkeypatch.setattr(
        botmod, "settings", replace(settings, webhook_base_url="https://example.test")
    )
    message, answers, _ = _message(555, first_name="Иван")
    message.bot = SimpleNamespace()
    asyncio.run(botmod.cmd_start(message))
    assert any("Телефон нужен" in text for text, _ in answers)




def test_temporary_notification_is_scheduled_for_deletion(monkeypatch):
    recorded = []

    async def save(*args, **kwargs):
        recorded.append((args, kwargs))

    class Bot:
        async def send_message(self, chat_id, text, **kwargs):
            return SimpleNamespace(message_id=42)

    monkeypatch.setattr(db, "save_event_notification", save)
    before = int(time.time())
    asyncio.run(botmod.send_temporary_notification(Bot(), 555, "notice"))
    assert recorded[0][0] == ("notice", 42, 555, 555, 42, "notice")
    assert before + 86400 <= recorded[0][1]["delete_at"] <= int(time.time()) + 86400














@pytest.mark.parametrize("data", ["slots:list", "slots:show:15", "slots:book:15",
                                  "slots:cancel:15", "attendees:list", "attendees:show:15"])
def test_legacy_schedule_buttons_only_open_app(monkeypatch, data):
    async def forbidden(*args, **kwargs):
        raise AssertionError("Старая кнопка не должна менять записи")

    monkeypatch.setattr(db, "book_training", forbidden)
    monkeypatch.setattr(db, "cancel_booking", forbidden)
    callback, answers, _, edits = _callback_with_message(555, data)
    dispatcher = botmod.create_dispatcher()
    router = dispatcher.sub_routers[0]
    async def run():
        for handler in router.callback_query.handlers:
            matched, _ = await handler.check(callback)
            if matched:
                await handler.callback(callback)
                return
        raise AssertionError("Кнопка не обработана")
    asyncio.run(run())
    assert "приложении" in answers[0][0]
    assert "приложении" in edits[0][0]
    assert edits[0][1].inline_keyboard[0][0].web_app is not None


def test_main_keyboard_and_legacy_command_open_app():
    keyboard = botmod._main_keyboard()
    assert len(keyboard.inline_keyboard) == 1
    assert keyboard.inline_keyboard[0][0].web_app is not None
    message, answers, _ = _message(555)
    asyncio.run(botmod.cmd_slots(message))
    assert "приложении" in answers[0][0]
    assert answers[0][1].inline_keyboard[0][0].web_app is not None


def test_bot_talks_to_telegram_only_through_configured_proxy(monkeypatch):
    """Сервер в РФ: весь трафик к Telegram обязан идти через BOT_PROXY."""
    proxy = "socks5://127.0.0.1:1080"
    monkeypatch.setattr(botmod, "settings", replace(settings, bot_proxy=proxy))
    bot = botmod.create_bot()
    assert bot.session is not None
    assert bot.session.proxy == proxy

    monkeypatch.setattr(botmod, "settings", replace(settings, bot_proxy=""))
    direct = botmod.create_bot()
    assert direct.session.proxy is None


def test_legacy_button_handles_uneditable_message():
    callback, answers, _, _ = _callback_with_message(555, "slots:book:15")

    async def fail_edit(*args, **kwargs):
        raise RuntimeError("message cannot be edited")

    callback.message.edit_text = fail_edit
    asyncio.run(botmod.cb_legacy_schedule(callback))
    assert "приложении" in answers[0][0]


def test_start_match_deep_link_opens_creation(monkeypatch):
    from app import inline_match
    async def no_op(*args, **kwargs): pass
    async def user(*args): return {'phone': '123'}
    calls = []
    async def show_form(message): calls.append(message)
    monkeypatch.setattr(db, 'is_coach_id', no_op)
    monkeypatch.setattr(db, 'upsert_user', no_op)
    monkeypatch.setattr(db, 'get_user', user)
    monkeypatch.setattr(inline_match, 'command', show_form)
    message, _, _ = _message(1001, text='/start match')
    message.bot = None
    asyncio.run(botmod.cmd_start(message))
    assert calls == [message]
