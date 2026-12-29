"""Ускоренный импорт aiogram.

``aiogram.types`` при импорте принудительно собирает pydantic-схемы для всех
600+ Telegram-типов. На одноядерном VPS это занимает десятки секунд, и всё
это время HTTP-сервер не может начать обслуживать Mini App. Нам же при
старте нужны единицы типов, а остальные — только когда реально приходит
апдейт или отправляется сообщение.

Модуль подменяет ``model_rebuild`` на время импорта ``aiogram.types`` (схемы
не строятся заранее), а затем восстанавливает его и собирает схему конкретной
модели лениво при первом создании/валидации. Версии aiogram и pydantic жёстко
зафиксированы в requirements.txt, поэтому поведение предсказуемо.
"""

from __future__ import annotations

from typing import Any

_installed = False
_original_rebuild: Any = None
_original_init: Any = None
_original_validate: Any = None
_types_module: Any = None
_types_namespace: dict[str, Any] | None = None


def _skip_model_rebuild(cls: Any, *args: Any, **kwargs: Any) -> bool:
    """Заглушка на время импорта: не собираем схемы всех типов сразу."""
    return False


def _namespace() -> dict[str, Any]:
    """Пространство имён, которое aiogram сам передаёт в model_rebuild."""
    global _types_namespace
    if _types_namespace is None:
        import typing

        from aiogram.client.default import Default

        namespace: dict[str, Any] = {
            "List": list,
            "Optional": typing.Optional,
            "Union": typing.Union,
            "Literal": typing.Literal,
            "Default": Default,
        }
        namespace.update(
            {name: getattr(_types_module, name) for name in _types_module.__all__}
        )
        _types_namespace = namespace
    return _types_namespace


def _ensure_built(model_cls: Any) -> None:
    """Собирает pydantic-схему модели при первом обращении."""
    if getattr(model_cls, "__pydantic_complete__", True):
        return
    _original_rebuild(model_cls, _types_namespace=_namespace())


def _patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
    _ensure_built(type(self))
    _original_init(self, *args, **kwargs)


def _patched_validate(cls: Any, *args: Any, **kwargs: Any) -> Any:
    _ensure_built(cls)
    return _original_validate(cls, *args, **kwargs)


def install() -> None:
    """Включает ленивую сборку pydantic-схем aiogram (однократно)."""
    global _installed, _original_rebuild, _original_init, _original_validate
    global _types_module

    if _installed:
        return

    import pydantic

    rebuild_descriptor = pydantic.BaseModel.__dict__["model_rebuild"]
    _original_rebuild = rebuild_descriptor.__func__
    _original_init = pydantic.BaseModel.__dict__["__init__"]
    _original_validate = pydantic.BaseModel.__dict__["model_validate"].__func__

    pydantic.BaseModel.model_rebuild = classmethod(_skip_model_rebuild)  # type: ignore[method-assign, assignment]
    try:
        import aiogram.types as types_module
    finally:
        pydantic.BaseModel.model_rebuild = rebuild_descriptor  # type: ignore[method-assign]

    _types_module = types_module
    pydantic.BaseModel.__init__ = _patched_init  # type: ignore[method-assign, assignment]
    pydantic.BaseModel.model_validate = classmethod(_patched_validate)  # type: ignore[method-assign, assignment]
    _installed = True
