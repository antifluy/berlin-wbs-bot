# berlin-wbs-bot

Telegram-бот для поиска съёмных квартир в Берлине под WBS (по умолчанию WBS 100). Работает на GitHub Actions, компьютер не нужен.

## Документация

- [Как работает бот](docs/how-it-works.md) — workflow, состояние, площадки, фильтры, защита state.
- [Квартиры, кнопки и уведомления](docs/features.md) — карточки, дедуп, «Скрыть»/«Откликнулся», напоминания, алерты.
- [WBS, команды и кнопки](docs/commands.md) — лимиты WBS и Jobcenter, все команды и меню.
- [Как дать бота другу](docs/sharing.md) — второй подписчик или отдельная копия, ручной запуск.

## Коротко

- Бот работает 24/7: workflow `flatbot` держит его онлайн до 5,5 часов (`python flatbot.py --loop`), затем сам запускает следующий запуск. Пока текущий работает, следующий ждёт в очереди и стартует сразу после его конца или отмены. Расписания cron нет: только self-chain и отдельный `watchdog`.
- Перед стартом бота workflow делает дымовую проверку (`python -m wbsbot.smoke`): компилирует код, загружает `config.json`, проверяет структуру `portals.json`, читает `state.json` (с резервной копией) и проверяет Telegram (`getMe`, `getWebhookInfo`). Сломанный коммит, конфиг, `portals.json`, нечитаемый state или плохой токен падают сразу, с алертом, а не через 2 часа молчания. Сетевая ошибка проверки Telegram не фатальна.
- Если `flatbot` падает 3 раза за 20 минут, следующий запуск ждёт 3–10 минут (`.github/scripts/backoff.sh`) — без шквала повторных падений.
- `state.json` и рабочая копия `config.json` живут в приватном репозитории `antifluy/berlin-wbs-bot-state`; публичный main во время работы бота не меняется. Снимок состояния сохраняется туда каждые ~2 минуты через `.github/scripts/state_snapshot.sh` (один коммит, `--amend` + `--force-with-lease`). `portals.json` в state не хранится: он всегда берётся из репозитория, а из state применяются только переключатели площадок (`portal_toggles`). Перед push скрипт проверяет новый `state.json`: битый или пустой файл, а также потеря подписчиков/пользователей/владельца отклоняются, хороший state не перезаписывается.
- ⚠️ Копия `config.json` из state перекрывает публичную версию: меняй настройки через бота или правь копию в state. Правки `portals.json` в публичном репозитории действуют сразу. Битые значения в `config.json` бот не роняет: заменяет их значениями по умолчанию и пишет предупреждение в лог. Если `state.json` побился, бот восстанавливает его из `state.backup.json`.
- Источники: inberlinwohnen, сайты застройщиков (площадки из `portals.json`), Kleinanzeigen, Immowelt, Ohne-Makler. Одна и та же квартира с разных площадок приходит один раз.
- `watchdog` проверяет бота каждые ~30 минут. Если бот молчит больше 2 часов — пишет всем подписчикам. Если запуск висит больше часа без циклов и `state.json` свежий — отменяет его и запускает `flatbot` заново; если `state.json` не сохраняется больше 30 минут — шлёт технический алерт владельцу. Отдельно он сообщает владельцу о битом/пустом `state.json` и о серии падений `flatbot` (3+ за 30 минут). Если поток событий завис (нет тика больше 10 минут), бот сам выходит с кодом 3, и следующий запуск его поднимает. Технические алерты (площадки, каталог, качество данных, размер state, watchdog) приходят только владельцу; его chat id можно задать в state/config или в секретах `OWNER_ID`/`OWNER_IDS`. Cooldown алертов — отдельно по каждому виду, и он начинается только после успешной отправки.
- Чтобы остановить бота: запусти `flatbot` вручную с `chain = false` и отмени текущий и ожидающий запуски. После правки `.github/workflows/*.yml` отмени текущий и ожидающий запуски и запусти нужный workflow вручную.

## Структура кода

`flatbot.py` — только точка входа, она вызывает `wbsbot.cli.main()`. Код бота лежит в пакете `wbsbot/` небольшими модулями по темам:

- `settings.py` (пути, константы, `config.json`), `config_check.py` (проверка и сброс битых значений конфига), `state_store.py`, `state_sanitize.py` (чистка мусора внутри `state.json`), `smoke.py` (дымовая проверка перед стартом), `logs.py`, `util.py`;
- `ads.py`, `sources/` (`ka.py`, `misc.py`, `ibw.py` — площадки), `wbs.py`, `filters.py`, `geo.py`, `dedup.py`, `marks.py`, `users.py`, `keywords.py`;
- `telegram.py`, `render.py`, `catalog.py`, `digest.py`, `letters.py`, `commands.py`, `admin.py`;
- `health.py`, `ingest.py`, `cycle.py`, `runtime.py`, `cli.py`;
- `ui.py`, `menus.py`, `menus_filters.py`, `menu_actions.py`, `callbacks.py` (диспетчер), `callbacks_filters.py` (кнопки фильтров), `callbacks_ads.py` (кнопки объявлений), `handlers.py`.

Парсер площадок застройщиков — пакет `portals/` (`store.py`, `text.py`, `page.py`, `fetch.py`, `api.py`); всё публичное реэкспортируется в `portals/__init__.py`. Резервная проверка молчания — `watchdog.py`. Общие shell-скрипты workflow лежат в `.github/scripts/`: `state_clone.sh` (клон приватного репозитория состояния), `state_snapshot.sh` (снимок `state.json`), `dispatch.sh` (запуск следующего workflow), `watchdog_save.sh` (сохранение `watchdog.json`), `backoff.sh` (пауза после серии падений).

Каждый модуль небольшой (до 16 КБ), импорты между модулями обычные (`from .marks import _key_flat_marked`), циклов импортов нет. Правки — через ветку и pull request: проверка `tests` (unittest) должна пройти до слияния в `main`; у владельца репозитория есть обход правила. Workflow-файлы `.github/workflows/*.yml` пушатся только с правами владельца (через приложение/интеграцию GitHub), обычный токен workflow их не меняет.

## Тесты

В репозитории юнит-тесты (`tests/test_*.py`, без сети и без Telegram; общие помощники и подмена функций — `tests/support.py`):

- кнопки и меню: `test_callbacks.py`, `test_menus.py`, `test_marks.py`, `test_letters.py`, `test_keywords.py`, `test_messages.py` (статусы отправки, `tg_call`, outbox);
- команды: `test_commands.py` (`/set`, `/list`, `/status`, `/portal`, `/admin`, `/start`, `/stop`);
- фильтры, WBS и карточки: `test_wbs.py`, `test_render.py`, `test_digest.py`, `test_ka.py`;
- состояние и данные: `test_catalog_trim.py`, `test_state_store.py` (восстановление из бэкапа, обрезка, `wbs_cache`, время снимка), `test_state_sanitize.py` (мусор внутри `state.json`), `test_smoke.py` (дымовая проверка), `test_alive.py`, `test_alerts.py` (алерты только владельцу, cooldown, размер state), `test_settings.py` (битый `config.json`);
- площадки: `test_portals.py` (парсинг, `autodiscover`, `fetch` с повторами, `discover`), `test_portals_store.py` (`portals.load()` на битом файле, `config_problems`);
- цикл, сценарии и CLI: `test_cycle.py` (сбой площадки или источника не останавливает цикл), `test_runtime.py` (длинный цикл, heartbeat, stall-watchdog, ошибки не роняют бота), `test_scenario.py` (сквозной сценарий: скан → новая квартира → снижение цены → «Скрыть» → снятие → `/list` → возврат), `test_cli.py`;
- надёжность: `test_watchdog.py` (fresh/active/recent/hung/failing/offline, битый state, перезапуск зависшего, cooldown по видам), `test_self_chain.py`, `test_workflow_state.py`, `test_workflow_script.py` (скрипт снимка state), `test_workflow_helpers.py` (`state_clone.sh`, `dispatch.sh`, `watchdog_save.sh`, `scripts/check.sh`), `test_workflows_yaml.py` (YAML workflow-файлов), `test_logging_privacy.py`, `test_state_dir.py`;
- структура кода: `test_structure.py` (все модули импортируются, нет циклов, размер до 16 КБ, публичные имена `portals`, `patch_all` не пропускает опечатки).

Локально:

```
BOT_TOKEN=1:test python -m unittest discover -s tests -v
bash scripts/check.sh
```

Workflow `tests` запускает тесты при каждом push и pull request в `wbsbot/**`, `portals/**`, `tests/**`, `scripts/**`, `.github/scripts/**`, workflow-файлы, `flatbot.py`, `watchdog.py`, `config.json`, `portals.json`, `requirements.txt`.

## Секреты

- `BOT_TOKEN` — токен бота от `@BotFather` (Settings → Secrets and variables → Actions).
- `STATE_DEPLOY_KEY` — deploy key приватного репозитория состояния с правом записи.
- `OWNER_ID` / `OWNER_IDS` (необязательно) — chat id владельца (или несколько через запятую) для технических алертов и прав владельца, если его нет в state/config.

Личные данные (подписчики, `state.json`, копии настроек, личные формулировки письма владельца `owner_letter`) в публичный репозиторий не попадают.
