"""Статические guardrails производительности интерфейса и деплоя."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "app" / "templates" / "index.html"
COACH = ROOT / "app" / "templates" / "coach.html"
DEPLOY = ROOT / "docs" / "DEPLOY.md"


def test_schedule_signature_ignores_seconds_left() -> None:
    index = INDEX.read_text()

    # seconds_left меняется каждую секунду; без исключения из сигнатуры
    # фоновый опрос пересобирал бы все карточки и заново грузил аватарки.
    assert "function scheduleSignature(trainings)" in index
    assert "key === 'seconds_left' ? undefined : value" in index
    assert "const signature = scheduleSignature(trainings);" in index
    assert "SCHEDULE_SIGNATURE = scheduleSignature(SCHEDULE_DATA);" in index
    assert 'data-lock-countdown="${t.id}"' in index
    assert "countdown.textContent =" in index


def test_coach_participant_actions_replace_only_their_card() -> None:
    coach = COACH.read_text()

    assert "function replaceCoachCard(updated)" in coach
    assert 'data-coach-card="${t.id}"' in coach
    assert "card.outerHTML = activeRow(updated);" in coach
    assert "if (!replaceCoachCard(result.training)) await refreshKeepingPlace();" in coach
    assert "if (!replaceCoachCard(r.training)) await refreshKeepingPlace();" in coach
    assert "if (!replaceCoachCard(res.training)) await refreshKeepingPlace();" in coach
    # Для остальных редких действий список не мигает экраном загрузки.
    assert "const keepRendered = Boolean(options && options.keepRendered);" in coach
    assert "await loadView({ keepRendered: true });" in coach


def test_nginx_gzip_covers_text_javascript() -> None:
    deploy = DEPLOY.read_text()

    assert (
        "gzip_types text/plain text/css text/javascript application/javascript "
        "application/json image/svg+xml;" in deploy
    )


def test_fast_feedback_ui_guardrails() -> None:
    index = INDEX.read_text()
    coach = COACH.read_text()
    match = (ROOT / "app" / "templates" / "match.html").read_text()
    base = (ROOT / "app" / "templates" / "base.html").read_text()

    # Шторки анимируются через visibility/transform, а не display:none.
    assert "visibility: hidden; pointer-events: none;" in base
    assert "transform: translateY(100%); transition: transform .24s var(--ease);" in base
    # Быстрый отклик кнопок и подсветка изменённой карточки.
    assert "transition: transform .08s var(--ease)" in base
    assert "@keyframes card-flash" in base
    assert ".btn.is-syncing::before" in base
    assert "function setBusy(btn, busy)" in base
    assert "function flashCard(el)" in base
    # Крупные зоны нажатия.
    assert ".btn--sm { min-height: 44px;" in base
    assert "width: 44px; height: 44px; border: 0; border-radius: 50%;" in base

    # Профиль открывается с известными данными, «о себе» догружается.
    assert "function profilePreviewFrom(el)" in base
    assert "async function openPlayerProfile(token, preview)" in base
    assert 'data-profile-name=' in index
    assert 'data-profile-name=' in coach
    assert 'data-profile-name=' in match
    assert "openPlayerProfile(profileToken, profilePreviewFrom(profileEl))" in coach
    assert "openPlayerProfile(profileToken, profilePreviewFrom(profileEl))" in match

    # Игрок: оптимистичная запись/отмена с откатом и повтором.
    assert "function optimisticTraining(t, willBook)" in index
    assert "function bookTraining(id, willBook)" in index
    assert "Не удалось. Карточка возвращена" in index
    # Чат: пузырь и статусы до ответа сервера, без тоста об успехе.
    assert "function chatBubbleHtml(m)" in base
    assert "отправляется…" in base
    assert "Не отправлено ·" in base
    assert 'data-chat-retry=' in base
    assert "function deliverMsg(item)" in index
    assert "Сообщение отправлено" not in index
    # Тренер: оптимистичные заявки, удаление без confirm и с «Вернуть».
    assert "function applyParticipantOptimistic(tid, uid, status)" in coach
    assert "function participantDecision(tid, uid, action)" in coach
    assert "function deleteTrainingOptimistic(id)" in coach
    assert "Не удалось. Заявка возвращена" in coach
    assert "Не удалось удалить. Карточка возвращена" in coach
    assert "confirm(`Снять тренировку?" not in coach
    assert "confirm(`Снять игрока" not in coach
    assert "function deliverCoachChat(item)" in coach
    assert "loadMessages();\n  } catch (e) { toast(e.message); }" not in coach
    # Матчи: карточка заменяется точечно, ответы API содержат новую карточку.
    assert 'data-match-card="${m.id}"' in match
    assert "function replaceMatchCard(updated, flash)" in match
    assert "function matchAction(kind, mid, uid)" in match
    assert "function deleteMatchOptimistic(mid, skipConfirm)" in match
    assert "if (created.match)" in match
