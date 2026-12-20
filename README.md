# berlin-wbs-bot

Telegram-бот для поиска съёмных квартир в Берлине (WBS). Работает на GitHub Actions, компьютер не нужен.

## Как работает

- Workflow `flatbot` запускается каждый час и держит бота онлайн до 5,5 часов (`python flatbot.py --loop`).
- Команды в Telegram бот получает сразу (long polling) и отвечает за несколько секунд.
- Квартиры бот ищет сам: площадки застройщиков (degewo, GESOBAU, HOWOGE, WBM), Kleinanzeigen и WG-Gesucht.
- Каждое новое подходящее объявление приходит в Telegram отдельной карточкой:
  застройщик, улица со ссылкой на Google Maps, площадь, цена, комнаты и ссылка на квартиру.
- Состояние (подписчики, просмотренные объявления, список найденных квартир) хранится в `state.json`.
- Токен бота задаётся в GitHub: Settings → Secrets and variables → Actions → `BOT_TOKEN`.

## Команды бота

- `/start` — подписаться на новые квартиры
- `/list` — список найденных квартир с деталями (`/list 25` — больше)
- `/now` — проверить площадки прямо сейчас
- `/filters` — текущие фильтры
- `/set filters.max_rent_warm 700` — поменять настройку
- `/portals` — статус площадок
- `/portal degewo on|off|reset` — включить/выключить площадку
- `/sources` — частные объявления (Kleinanzeigen, WG-Gesucht)
- `/pause`, `/resume`, `/stats`, `/stop`

## Ручной запуск

Actions → flatbot → Run workflow. Обычно это не нужно: бот работает сам.
