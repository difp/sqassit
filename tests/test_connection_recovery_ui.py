"""Guardrails for Mini App recovery after temporary network failures."""

from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "app" / "templates" / "base.html"
INDEX = Path(__file__).resolve().parents[1] / "app" / "templates" / "index.html"


def test_get_requests_retry_but_mutations_do_not() -> None:
    html = BASE.read_text()

    assert "const GET_RETRY_DELAYS_MS = [0, 900, 2500];" in html
    assert "const isGet = method.toUpperCase() === 'GET';" in html
    assert "const retryDelays = isGet ? GET_RETRY_DELAYS_MS : [0];" in html
    assert "isRetryableRequestError" in html
    # Фоновые запросы — 6 с, первичная загрузка — 12 с.
    assert "setTimeout(() => controller.abort(), timeoutMs)" in html
    assert "const REQUEST_TIMEOUT_MS = 6000;" in html


def test_connection_error_can_recover_without_webview_reload() -> None:
    html = BASE.read_text()

    assert "Нет соединения с приложением" in html
    assert "retryAppConnection" in html
    assert "window.addEventListener('online', () => {" in html
    assert "document.addEventListener('visibilitychange'" in html
    assert "window.PAGE_REFRESH" in html
    assert 'id="app-auth-reload"' in html


def test_connection_error_is_non_blocking_banner_with_auto_retry() -> None:
    html = BASE.read_text()

    # Сетевой сбой показывает компактную плашку поверх контента, а не
    # полноэкранную заглушку, и сам повторяет восстановление с backoff.
    assert ".app-auth-error.is-connection {" in html
    assert "box.classList.toggle('is-connection', Boolean(isConnectionError));" in html
    assert "const RECOVERY_DELAYS_MS = [2500, 5000, 10000, 20000, 30000];" in html
    assert "scheduleConnectionRecovery(nextRecoveryDelay());" in html
    assert "Повторная попытка через " in html
    assert 'id="app-auth-error-status"' in html
    # Успешный фоновый запрос не ждёт конца паузы, а сразу запускает восстановление.
    assert "if (!recoveryBusy && connectionBannerVisible()) {" in html


def test_hidden_webview_timeout_retries_without_spending_attempt() -> None:
    html = BASE.read_text()

    # Свёрнутый WebView замораживает сеть: таймаут после возврата — не повод
    # считать соединение потерянным и расходовать попытку.
    assert "if (isGet && aborted && document.hidden) {" in html
    assert "await waitUntilVisible();" in html
    assert "attempt -= 1;" in html


def test_match_page_restores_coach_button_after_recovery() -> None:
    match = (BASE.parent / "match.html").read_text()

    assert "window.PAGE_REFRESH = async () => {" in match
    assert "if (add && APP.me) add.hidden = false;" in match


def test_bfcache_restore_refreshes_without_reload() -> None:
    html = BASE.read_text()

    # Перезагрузка из bfcache сохраняет старый initData и даёт пустой экран;
    # вместо неё перезапрашиваем профиль/данные.
    assert "if (!event.persisted || typeof window.PAGE_REFRESH !== 'function') return;" in html
    assert "APP.refresh()" in html
    assert "setTimeout(hideAppLoader, 4000);" in html


def test_expired_session_offers_reopen() -> None:
    html = BASE.read_text()

    assert 'id="app-auth-close"' in html
    assert "Сессия устарела" in html
    assert "tg.close()" in html
    assert "canReopen" in html


def test_session_token_is_kept_in_session_storage() -> None:
    html = BASE.read_text()

    assert "SESSION_TOKEN_KEY" in html
    assert "sessionStorage.setItem(SESSION_TOKEN_KEY" in html
    assert "headers['X-Session-Token'] = SESSION_TOKEN" in html
    assert "res.headers.get('X-Session-Token')" in html


def test_initial_requests_have_longer_timeout() -> None:
    html = BASE.read_text()

    assert "const REQUEST_TIMEOUT_MS = 6000;" in html
    assert "const INITIAL_REQUEST_TIMEOUT_MS = 12000;" in html
    assert "timeout: INITIAL_REQUEST_TIMEOUT_MS" in html


def test_telegram_script_is_versioned() -> None:
    html = BASE.read_text()

    assert "/static/telegram-web-app.js?v={{ asset_version }}" in html


def test_local_cache_paints_schedule_instantly_and_revalidates() -> None:
    base = BASE.read_text()
    index = INDEX.read_text()

    # Повторное открытие рисует прошлый снимок сразу из localStorage, даже
    # если Telegram SDK ещё не загрузился: id пользователя берём из initData.
    assert "const CACHE_TTL_MS = 24 * 60 * 60 * 1000;" in base
    assert "const CACHE_PREFIX = 'sqassit:cache:{{ asset_version }}:';" in base
    assert "localStorage.getItem(" in base
    assert "split('&').find(p => p.startsWith('user='))" in base
    assert "const cachedCoach = (APP.me && !APP.me.is_coach) ? null : cacheRead('schedule-coach');" in index
    assert "cacheWrite('schedule-coach', data.trainings);" in index
    assert "renderCoachTrainings(cachedCoach);" in index
    # Стартовый экран не ждёт медленный запрос пробок.
    assert "loadTraffic();\nPromise.allSettled([loadSchedule({ timeout: INITIAL_REQUEST_TIMEOUT_MS })]).then(() => {" in index


def test_telegram_sdk_is_async_and_init_data_has_hash_fallback() -> None:
    html = BASE.read_text()

    # Зависший /static/telegram-web-app.js не должен блокировать парсер и
    # оставлять экран «Загружаем…»: SDK подключается асинхронно, а initData
    # до его загрузки берётся из #tgWebAppData.
    assert '<script src="/static/telegram-web-app.js' not in html
    assert "script.src = '/static/telegram-web-app.js?v={{ asset_version }}';" in html
    assert "script.async = true;" in html
    assert "function initDataFromLocationHash()" in html
    assert "part.slice(0, eq) === 'tgWebAppData'" in html
    assert "const INIT_DATA = fromTg || fromHash;" in html
    assert "initTelegramWebApp();" in html


def test_match_tab_uses_spinning_squash_ball() -> None:
    html = BASE.read_text()

    # На вкладке «Матч» — маленький сквош-мяч с двумя симметричными жёлтыми
    # точками, который вращается; статичная SVG-иконка и большой мяч на
    # странице матча не нужны.
    assert ".tab-ball {" in html
    assert "animation: tab-ball-spin 5.4s linear infinite;" in html
    assert "@keyframes tab-ball-spin" in html
    assert "prefers-reduced-motion" in html
    tab_section = html.split('data-tab="match"', 1)[1].split("</a>", 1)[0]
    assert 'class="tab-ball"' in tab_section
    assert tab_section.count('class="tab-ball__dot"') == 2
    assert "<circle" not in tab_section
    match = (BASE.parent / "match.html").read_text()
    assert "match-hero" not in match
    assert "match-ball" not in match


def test_coach_sections_moved_to_profile_without_crm_jargon() -> None:
    html = INDEX.read_text()

    coach_panel = html.split('id="coach-panel"', 1)[1].split("</section>", 1)[0]
    assert "CRM" not in coach_panel
    assert "coach-crm-details" not in html
    assert "Игроки (CRM)" not in html
    assert "Сообщения игроков" not in html
    # Тренерские разделы открываются из профиля отдельными шторками.
    assert 'id="profile-tools"' in html
    assert "Игроки и заметки" in html
    for sheet_id in (
        "coach-players-sheet",
        "coach-messages-sheet",
        "coach-apps-sheet",
        "coach-registry-sheet",
    ):
        assert f'id="{sheet_id}"' in html
    assert "openCoachToolSheet" in html


def test_player_never_sees_coach_panel_and_coach_cache_is_dropped() -> None:
    base = BASE.read_text()
    index = INDEX.read_text()

    # Панель скрыта в разметке, показывается только тренеру, а при ответе
    # игрока принудительно скрывается и тренерский кэш удаляется.
    assert '<section class="coach-panel" id="coach-panel" hidden>' in index
    assert "const cachedCoach = (APP.me && !APP.me.is_coach) ? null : cacheRead('schedule-coach');" in index
    assert "// Игрок не должен видеть тренерскую панель даже после смены роли." in index
    assert "stateIsCoach = false;" in index
    assert "if (panel) panel.hidden = true;" in index
    assert "function cacheRemove(name)" in base
    assert "cacheRemove('schedule-coach');" in index


def test_coach_add_button_fits_panel_header_and_queue_badge_is_conditional() -> None:
    base = BASE.read_text()
    index = INDEX.read_text()

    # Кнопка создания занятия — компактная акцентная пилюля в строке
    # заголовка, а не тяжёлая primary-кнопка с тенью.
    assert 'class="coach-panel__head"' in index
    assert 'class="btn btn--sm coach-add-btn"' in index
    assert ">Добавить занятие</button>" in index
    assert "btn btn--sm btn--primary\" id=\"coach-create-btn\"" not in index
    assert ".coach-add-btn {" in base
    assert ".coach-add-btn[aria-expanded=\"true\"]" in base
    # Бейдж очереди показывается только когда в ней кто-то есть.
    assert "wait ? `<span class=\"badge badge--muted\">Очередь: ${wait}</span>` : ''" in index
    assert "${badges ? `<div class=\"t-badges\">${badges}</div>` : ''}" in index
    # День недели в заголовке дня — в масштабе времени занятия.
    assert "font-size: 22px; font-weight: 600; line-height: 1.15; letter-spacing: -.01em;" in base
    assert ".day-label > span:first-child { text-transform: capitalize; }" in base
    assert ".day-label { font-size: 19px; }" in base


def test_coach_edit_and_add_player_use_full_sheets_not_prompts() -> None:
    html = INDEX.read_text()

    # Модерация занятия: полноценные шторки вместо prompt().
    assert 'id="edit-training-sheet"' in html
    form = html.split('<form id="edit-training-form">', 1)[1].split("</form>", 1)[0]
    for field in (
        "training_type", "date", "time", "level", "capacity",
        "duration_min", "venue", "reminder_enabled", "rem_hours", "rem_minutes",
    ):
        assert f'name="{field}"' in form, field
    assert "function openEditTraining(" in html
    assert "function handleCoachAction(" in html
    assert "data-c-transfer=" in html
    assert "function openCancelTraining(" in html
    assert 'id="cancel-training-sheet"' in html
    assert "prompt('Название тренировки'" not in html
    assert "prompt('Telegram ID или @username игрока'" not in html
    assert "prompt('Telegram ID или @username соавтора'" not in html
    assert "prompt('Причина отмены" not in html

    # Ручная запись игрока: поиск по базе и занятые позиции.
    assert 'id="book-sheet"' in html
    assert 'id="book-search"' in html
    assert 'id="book-status"' in html
    assert "function openBook(" in html
    assert "function loadBookPlayers(" in html
    assert "BOOK.taken" in html
    assert "Игрок уже записан на это занятие" in html
    assert "Мест нет — игрок встанет в очередь" in html
    assert "`/api/coach/trainings/${id}/participants`, 'POST'" in html

    # Соавторы и передача занятия — выбором тренера, а не вводом в prompt.
    assert 'id="coauthors-sheet"' in html
    assert "function openCoauthors(" in html
    assert 'id="transfer-sheet"' in html
    assert "function openTransfer(" in html
    assert "function closeAllCoachSheets(" in html

    # Напоминание при создании занятия тоже сохранилось.
    create_form = html.split('<form id="coach-create-form">', 1)[1].split("</form>", 1)[0]
    assert 'name="reminder_enabled"' in create_form
    assert 'name="rem_hours"' in create_form
    assert 'name="rem_minutes"' in create_form
    assert "reminder_offset_min: hours * 60 + minutes" in html


def test_coach_messages_block_is_interactive_and_complete() -> None:
    html = INDEX.read_text()

    # Список чатов показывает аватар, последнее сообщение, время и бейдж.
    assert "chatPreview(c)" in html
    assert "chatShortTime(c.last_at)" in html
    assert 'class="chat-thread-row" data-coach-chat=' in html
    assert "data.conversations || []" in html
    assert "threads || data.conversations" not in html

    # Чат тренера: заголовок, возврат к списку, история, черновик, опрос и retry.
    assert 'id="coach-chat-back"' in html
    assert 'id="coach-chat-peername"' in html
    assert "function renderCoachChatPeer(" in html
    assert "function loadCoachChat(" in html
    assert "chatMessagesHtml(data.messages" in html
    assert "client_id: item.client_id" in html
    assert "COACH_CHAT_OUTBOX" in html
    assert "startCoachChatPolling()" in html
    assert "stopCoachChatPolling()" in html
    assert "syncCoachLoadEarlier()" in html
    assert "data-coach-chat-close" in html
    assert "reloadCoachChat" not in html
    assert html.count("created_at: item.created_at") >= 2

    # Кнопки внутри шторок тренерских разделов работают через делегирование.
    assert "document.addEventListener('click', async (ev) => {" in html
    assert "document.getElementById('coach-registry-add')" in html
    assert "data-approve" not in html
    # Ссылка из уведомления тренеру открывает тренерский чат.
    assert "if (APP.me && APP.me.is_coach) await openCoachChat(peer, '')" in html


def test_coach_panel_audit_fixes_keep_buttons_working() -> None:
    html = INDEX.read_text()

    # Доп. тренировка: игроки не видят кнопок подтверждения корта, а тренер
    # не видит кнопок ответа игроков; после закрытого предложения тренер
    # снова может предложить новый слот.
    assert "const activeOffer = offer && offer.active ? offer : null;" in html
    assert "else if (!stateIsCoach && (activeOffer || cand)) {" in html
    assert "if (stateIsCoach && activeOffer && activeOffer.status === 'pending_coach')" in html
    assert "if (stateIsCoach && ex.candidate && !activeOffer)" in html
    assert "Ждём ответа игроков на предложение." in html

    # Начать чат с игроком можно из участников занятия и из «Игроки и заметки».
    assert 'data-coach-chat="${p.telegram_id}"' in html
    assert 'data-coach-chat-name="${esc(p.first_name || \'Игрок\')}"' in html
    assert "COACH_CHAT_USER = Number(userId) || userId;" in html
    assert "if (COACH_CHAT_USER !== requestedUser) return;" in html
    assert "if (COACH_CHAT_USER !== userId || !coachChatSheet.classList.contains('is-open')) return;" in html

    # Заметка тренера — отдельная шторка, а не prompt(); телефон приходит с сервера.
    assert 'id="player-note-sheet"' in html
    assert "function openPlayerNote(" in html
    assert "prompt('Заметка об игроке" not in html
    assert 'data-crm-notes="${esc(p.notes || \'\')}"' in html

    # Тренеру не показывается «Стать тренером», а тип занятия влияет на название.
    assert "if (applySection) applySection.hidden = isCoach;" in html
    assert "if (!APP.me || APP.me.is_coach) {" in html
    assert "if (ev.target?.name !== 'kind') return;" in html
    assert "f.training_type.value = ev.target.value;" in html

    # Создание из истории/корзины переключает на активные занятия, а
    # обновление страницы в истории не рисует активные как прошедшие.
    assert "function setCoachSegment(view)" in html
    assert "COACH_VIEW = 'active';" in html
    assert "setCoachSegment('active');" in html
    assert "if (COACH_VIEW !== 'active') return;" in html
    assert "const scheduleRefresh = (APP.me && APP.me.is_coach && COACH_VIEW !== 'active')" in html

    # На узком экране три вкладки «Активные / История / Корзина» остаются
    # в один ряд, а не переносятся сеткой 2+1.
    base = BASE.read_text()
    assert ".segmented { display: grid; grid-template-columns: 1fr 1fr; }" not in base
    assert ".segmented { display: grid; grid-auto-flow: column; grid-auto-columns: minmax(0, 1fr); }" in base

    # Быстрое переключение вкладок не даёт старому ответу перерисовать чужой
    # список и не сбивает активную вкладку.
    assert "let coachViewRequest = 0;" in html
    assert "if (request !== coachViewRequest || COACH_VIEW !== view) return;" in html
    assert "coachViewRequest += 1;" in html

    # Под выбранной вкладкой не остаются карточки другого списка: активные
    # всегда рисуются как активные, история/корзина — только в #coach-list,
    # при смене вкладки старый список заменяется заглушкой загрузки.
    assert "let COACH_LIST_RENDERED = null;" in html
    assert "COACH_LIST_RENDERED !== view" in html
    assert "schedule.innerHTML = trainings.map(t => coachTrainingCard(t, true)).join('');" in html
    assert "COACH_VIEW === 'history' ? coachHistoryCard(t)" not in html
    assert "COACH_VIEW === 'deleted' ? deletedCoachCard(t)" not in html
    assert "setCoachSegment(view);" in html
    assert "hideScheduleError();" in html
    assert "view === 'deleted' ? 'Корзина пуста.' : 'История пуста.'" in html

    # Все три вкладки рисуют карточки в одном месте под панелью, а не
    # прыгают между внутренним списком панели и общим расписанием.
    panel = html.split('id="coach-panel"', 1)[1].split('</section>', 1)[0]
    assert 'id="coach-list"' not in panel
    assert '<div id="schedule"></div>\n<div id="coach-list" hidden></div>' in html


def test_coach_active_view_has_no_stale_loading_placeholder() -> None:
    html = INDEX.read_text()

    # Активные занятия тренера рисуются в #schedule; заглушка «Загружаем
    # занятия…» в панели не должна оставаться под переключателем навсегда.
    assert '<div id="coach-list" hidden></div>' in html
    assert "Загружаем занятия…" not in html
    assert "function setCoachViewVisibility(view)" in html
    assert "setCoachViewVisibility('active');" in html
    coach_render = html.split("function renderCoachTrainings", 1)[1].split(
        "function deletedCoachCard", 1
    )[0]
    assert "hideAppLoader();" in coach_render
    assert "setCoachViewVisibility('active');" in coach_render


def test_background_refresh_does_not_supersede_initial_schedule() -> None:
    html = INDEX.read_text()

    # Иначе ответ первичной загрузки выбрасывается, а ошибка фонового
    # запроса молча скрывается — остаётся пустой экран без объяснения.
    assert "if (background && (scheduleLoading || !initialScheduleDone)) return;" in html
    assert "showScheduleError" in html
    assert 'id="schedule-error"' in html


def test_401_waits_for_late_init_data_and_retries_once() -> None:
    html = BASE.read_text()

    # Просроченная сессия + ещё не заполненная Telegram initData раньше давали
    # 401 на всех первых запросах, и экран оставался пустым до «Повторить».
    assert "let authRetried = false;" in html
    assert "await waitForInitData(4000, true);" in html
    assert "INIT_DATA_GAVE_UP" in html


def test_client_timing_is_reported_without_user_data() -> None:
    html = BASE.read_text()

    assert "'/api/client-timing'" in html
    assert "navigator.sendBeacon" in html
    assert "reportClientTiming('pagehide')" in html
    # Отчёт не должен содержать профиль или initData.
    assert 'initData:' not in html.split("const payload = {", 1)[1].split("};", 1)[0]


def test_401_does_not_erase_a_newer_session_token() -> None:
    html = BASE.read_text()

    # Параллельный /api/me мог выдать новый токен, пока запрос летел со старым.
    assert "const sentSession = SESSION_TOKEN;" in html
    assert "if (SESSION_TOKEN === sentSession) storeSessionToken('');" in html
