"""Keyboard helpers, button labels and command list."""
from __future__ import annotations

from .marks import _key_flat_marked


def _page_keyboard(keys: list[str], next_offset: int | None = None,
                   chat_id=None, st: dict | None = None) -> dict | None:
    rows: list[list[dict]] = []
    for i, key in enumerate(keys):
        if not key or len("letter|" + str(key)) > 64:
            continue
        suffix = f" {i + 1}" if len(keys) > 1 else ""
        done = (_key_flat_marked(st, chat_id, key, "applied_by_user")
                if (st is not None and chat_id is not None) else False)
        rows.append([
            {"text": f"🙈 Скрыть{suffix}", "callback_data": "hide|" + str(key)},
            {"text": (f"✅ Отправлено{suffix}" if done
                      else f"✅ Откликнулся{suffix}"),
             "callback_data": "app|" + str(key)},
            {"text": f"✉️ Письмо{suffix}", "callback_data": "letter|" + str(key)},
        ])
    if next_offset is not None:
        rows.append([{"text": "Ещё ➡️", "callback_data": f"more|{next_offset}"}])
    return {"inline_keyboard": rows} if rows else None


DISTRICTS_UI = [
    ("Mitte", "Митте"),
    ("Friedrichshain", "Фридрихсхайн-Кройцберг"),
    ("Pankow", "Панков"),
    ("Charlottenburg", "Шарлоттенбург-Вильмерсдорф"),
    ("Spandau", "Шпандау"),
    ("Steglitz", "Штеглиц-Целендорф"),
    ("Tempelhof", "Темпельхоф-Шёнеберг"),
    ("Neukölln", "Нойкёльн"),
    ("Treptow", "Трептов-Кёпеник"),
    ("Marzahn", "Марцан-Хеллерсдорф"),
    ("Lichtenberg", "Лихтенберг"),
    ("Reinickendorf", "Райникендорф"),
]


BTN_HOME = "🏠 Мой поиск"


BTN_FILTERS = "⚙️ Фильтры"


BTN_LIST = "📋 Список квартир"


BTN_APPLY = "📝 Письмо"


BTN_STATUS = "📊 Статус"


BTN_HELP = "❓ Помощь"


REMOVE_KEYBOARD = {"remove_keyboard": True}


UI_KEYS = {
    "rent": "filters.max_rent_warm",
    "smin": "filters.min_size_m2",
    "smax": "filters.max_size_m2",
    "rmin": "filters.min_rooms",
    "rmax": "filters.max_rooms",
    "metro": "filters.max_walk_min_to_metro",
    "hh": "household_size",
    "wbs": "wbs_level",
    "chance": "filters.min_jobcenter_chance",
    "near": "filters.near_limit_pct",
    "remind": "apply_remind_hours",
}


CHANCE_UI = [("high", "высокий"), ("medium", "средний"),
             ("low", "низкий"), ("any", "любой")]


BOT_COMMANDS = [
    ("menu", "🏠 Мой поиск — сводка и пауза"),
    ("filters", "⚙️ Фильтры — цена, площадь, комнаты, районы"),
    ("list", "📋 Список квартир"),
    ("apply", "📝 Письмо арендодателю"),
    ("status", "📊 Статус поиска"),
    ("help", "❓ Помощь"),
    ("limit", "Лимиты Jobcenter"),
    ("wbs", "Требования WBS"),
    ("now", "Проверить площадки сейчас"),
    ("sources", "Источники объявлений"),
    ("portals", "Площадки застройщиков"),
    ("stats", "Статистика"),
    ("admin", "👥 Админ-панель (владелец)"),
    ("pause", "Пауза"),
    ("resume", "Продолжить поиск"),
    ("stop", "Отписаться"),
]


def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _kb(rows: list) -> dict:
    return {"inline_keyboard": [r for r in rows if r]}


def _num_out(v) -> str:
    try:
        return f"{float(v):g}".replace(".", ",")
    except (TypeError, ValueError):
        return str(v)


def _opt_rows(opts, cur, alias: str, suffix: str = "") -> list:
    rows: list = []
    pair: list = []
    for v in opts:
        active = cur is not None and _num_out(cur) == _num_out(v)
        label = ("✅ " if active else "") + f"{_num_out(v)}{suffix}"
        pair.append(_btn(label, f"f|s|{alias}|{_num_out(v)}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    return rows
