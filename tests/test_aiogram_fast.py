"""Ускоренный импорт aiogram: схемы pydantic собираются лениво."""

from __future__ import annotations

from pathlib import Path

import app.aiogram_fast as fast
from app import bot as botmod  # noqa: F401  (включает ленивый импорт)
from app import inline_match as inline_match_mod  # noqa: F401

ROOT = Path(__file__).resolve().parents[1] / "app"


def test_aiogram_models_are_built_on_first_use() -> None:
    from aiogram.types import InlineKeyboardButton, Update, WebAppInfo

    fast.install()  # повторный вызов безопасен

    # Модели, не использованные при импорте, собираются при создании/валидации.
    button = InlineKeyboardButton(
        text="Открыть", web_app=WebAppInfo(url="https://sqassit.ru/")
    )
    assert button.text == "Открыть"
    assert button.web_app is not None
    assert button.web_app.url == "https://sqassit.ru/"

    update = Update.model_validate(
        {
            "update_id": 1,
            "message": {
                "message_id": 2,
                "date": 1,
                "chat": {"id": 1, "type": "private"},
                "text": "привет",
            },
        }
    )
    assert update.update_id == 1
    assert update.message is not None
    assert update.message.text == "привет"


def test_shim_installed_before_aiogram_in_every_entry_module() -> None:
    for name in ("bot.py", "main.py", "inline_match.py"):
        source = (ROOT / name).read_text()
        assert source.index("aiogram_fast.install()") < source.index("from aiogram")
