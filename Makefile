# Makefile — локальные команды.
# Использование: make help

# Приоритет: Python 3.11, затем 3.12, затем системный python3 (3.11+).
PYTHON_VERSION ?= $(shell command -v python3.11 || command -v python3.12 || command -v python3)
VENV ?= .venv
PYTHON ?= $(VENV)/bin/python
PORT ?= 8000
DB_PATH ?= ./data/squash.db
XRAY_CONFIG ?= /usr/local/etc/xray/config.json
XRAY_OWNER ?=
SUBSCRIPTION_FILE ?= /etc/xray-subscription.url

.DEFAULT_GOAL := help
.PHONY: help venv install install-prod native run test lint typecheck audit xray-config xray-update backup release clean

help: ## Показать список команд
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

venv: ## Создать виртуальное окружение (если ещё нет)
	@test -x $(PYTHON) || ( $(PYTHON_VERSION) -m venv $(VENV) && $(PYTHON) -m pip install --upgrade pip )

install: venv ## Установить зависимости для разработки
	$(PYTHON) -m pip install -r requirements-dev.txt

install-prod: venv ## Установить только production-зависимости
	$(PYTHON) -m pip install -r requirements.txt

native: venv ## Собрать Rust-расширение sqassit_native (ускоряет отдачу HTML)
	VIRTUAL_ENV="$(abspath $(VENV))" PATH="$(abspath $(VENV))/bin:$$PATH" \
		$(PYTHON) -m maturin develop --release \
		--manifest-path rust/sqassit-native/Cargo.toml

run: ## Запустить приложение на PORT (по умолчанию 8000)
	$(PYTHON) -m uvicorn app.main:app --host 0.0.0.0 --port $(PORT) --proxy-headers

test: ## Тесты
	$(PYTHON) -m pytest -q

lint: ## Проверка стиля (ruff)
	$(PYTHON) -m ruff check app tests scripts

typecheck: ## Проверка типов (mypy)
	$(PYTHON) -m mypy

audit: ## Проверка зависимостей (pip-audit)
	$(PYTHON) -m pip_audit -r requirements.txt

xray-config: ## Сгенерировать Xray config из VLESS_URL
	@test -n "$(VLESS_URL)" || (echo "Укажите VLESS_URL=vless://..."; exit 1)
	$(PYTHON) scripts/xray_vless.py "$(VLESS_URL)" --write "$(XRAY_CONFIG)"

xray-update: ## Обновить Xray config из subscription и перезапустить Xray
	sudo $(PYTHON) scripts/update_xray_config.py \
		--url-file "$(SUBSCRIPTION_FILE)" \
		--write "$(XRAY_CONFIG)" \
		$(if $(XRAY_OWNER),--owner "$(XRAY_OWNER)",) \
		--restart

backup: ## Бэкап SQLite в data/backup-<дата>.db
	@set -a; [ -f .env ] && . ./.env; set +a; \
	DB_PATH="$${DB_PATH:-$(DB_PATH)}" $(PYTHON) -c "import os, sqlite3, time; p=os.environ['DB_PATH']; d=os.path.dirname(p) or '.'; os.makedirs(d, exist_ok=True); src=sqlite3.connect(p); dst=sqlite3.connect(os.path.join(d, 'backup-' + time.strftime('%Y%m%d-%H%M%S') + '.db')); src.backup(dst); dst.close(); src.close(); print('backup ok')"

release: ## Показать чек-лист релиза
	@echo "Чек-лист релиза:"
	@echo "  1. .env заполнен (BOT_TOKEN, COACH_TELEGRAM_ID), ALLOW_DEV_INIT_DATA=false, ENABLE_API_DOCS=false"
	@echo "  2. HTTPS reverse-proxy настроен; при webhook — WEBHOOK_BASE_URL и WEBHOOK_SECRET (>=32)"
	@echo "  3. make install && make test (на сервере — make install-prod)"
	@echo "  4. systemctl restart sqassit && curl -fsS http://127.0.0.1:8000/readyz"
	@echo "  5. Открыть бота, /start, проверить расписание и запись"
	@echo "  6. Настроить регулярный бэкап (make backup по cron)"

clean: ## Удалить кэши и сборку (данные в ./data НЕ трогает)
	rm -rf __pycache__ app/__pycache__ tests/__pycache__ .pytest_cache .mypy_cache .ruff_cache \
		rust/sqassit-native/target dist-native
