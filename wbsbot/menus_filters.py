"""Filter menu keyboards and the MENU_BUILDERS table."""
from __future__ import annotations

from .keywords import _filter_lines
from .menus import _near_menu, _prio_menu, _remind_menu, _words_menu
from .ui import CHANCE_UI, DISTRICTS_UI, _btn, _kb, _num_out, _opt_rows


def _filters_menu(cfg: dict):
    text = ("⚙️ <b>Критерии поиска</b>\n\n" + "\n".join(_filter_lines(cfg))
            + "\n\nНовое значение сохраняется сразу и работает со следующего прогона "
              "(обычно через 1–2 минуты; с приоритетом — примерно через минуту).\n"
              "Выбери раздел:")
    kb = _kb([
        [_btn("💶 Цена", "f|price"), _btn("📐 Площадь", "f|size")],
        [_btn("🚪 Комнаты", "f|rooms"), _btn("🗺 Районы", "f|dist")],
        [_btn("🚇 До метро", "f|metro"), _btn("🏛 Jobcenter", "f|chance")],
        [_btn("⭐ Приоритетные районы", "f|prio")],
        [_btn("🔤 Слова в объявлении", "f|words")],
        [_btn("🔎 Почти подходит", "f|near"), _btn("⏰ Напоминания", "f|remind")],
        [_btn("👤 Профиль (чел., WBS)", "f|profile")],
        [_btn("🏠 Мой поиск", "f|home")],
    ])
    return text, kb


def _price_menu(cfg: dict):
    cur = int((cfg.get("filters") or {}).get("max_rent_warm") or 0)
    rows = _opt_rows([400, 450, 500, 550, 600, 650, 700, 750, 800, 900, 1000],
                     cur, "rent", " €")
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    text = ("💶 <b>Максимальная цена</b>\n"
            "Тёплая аренда (с отоплением), € в месяц.\n"
            f"Сейчас: {'до ' + str(cur) + ' €' if cur else 'без ограничения'}.\n"
            "Выбери вариант:")
    return text, _kb(rows)


def _size_menu(cfg: dict):
    f = cfg.get("filters") or {}
    smin = f.get("min_size_m2") or 0
    smax = f.get("max_size_m2") or 0
    rows = [
        [_btn(f"Минимум: {_num_out(smin)} м²" if smin else "Минимум: не задан",
              "f|sizemin")],
        [_btn(f"Максимум: {_num_out(smax)} м²" if smax else "Максимум: не задан",
              "f|sizemax")],
        [_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")],
    ]
    text = ("📐 <b>Площадь квартиры</b>\n"
            f"Сейчас: {_num_out(smin) if smin else '0'}–{_num_out(smax) if smax else '∞'} м²\n"
            "Выбери, что изменить:")
    return text, _kb(rows)


def _smin_menu(cfg: dict):
    cur = (cfg.get("filters") or {}).get("min_size_m2") or 0
    rows = _opt_rows([15, 20, 25, 30, 35, 40], cur, "smin", " м²")
    rows.append([_btn("🔙 Назад", "f|size"), _btn("🏠 Мой поиск", "f|home")])
    return "📐 <b>Минимальная площадь</b>\nВыбери вариант:", _kb(rows)


def _smax_menu(cfg: dict):
    cur = (cfg.get("filters") or {}).get("max_size_m2") or 0
    rows = _opt_rows([30, 35, 40, 45, 50, 55, 60, 70, 80], cur, "smax", " м²")
    rows.append([_btn("🔙 Назад", "f|size"), _btn("🏠 Мой поиск", "f|home")])
    return "📐 <b>Максимальная площадь</b>\nВыбери вариант:", _kb(rows)


ROOM_PRESETS = [(1, 1, "1 комната"), (1, 2, "до 2 комнат"),
                (1, 3, "до 3 комнат"), (2, 3, "2–3 комнаты"),
                (0, 0, "без ограничений")]


def _rooms_menu(cfg: dict):
    f = cfg.get("filters") or {}
    cur = (float(f.get("min_rooms") or 0), float(f.get("max_rooms") or 0))
    rows = []
    for a, b, label in ROOM_PRESETS:
        act = cur == (float(a), float(b))
        rows.append([_btn(("✅ " if act else "") + label, f"f|rooms|{a}|{b}")])
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    return "🚪 <b>Количество комнат</b>\nВыбери вариант:", _kb(rows)


def _dist_menu(cfg: dict):
    sel = [str(x) for x in ((cfg.get("filters") or {}).get("districts") or [])]
    rows = []
    for kw, label in DISTRICTS_UI:
        act = kw in sel
        rows.append([_btn(("✅ " if act else "▫️ ") + label, f"f|d|{kw}")])
    rows.append([_btn("🌐 Весь Берлин (сбросить)", "f|distclear")])
    rows.append([_btn("⭐ Приоритетные районы", "f|prio")])
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    text = ("🗺 <b>Районы Берлина</b>\n"
            "Нажми на район, чтобы выбрать или убрать. Можно выбрать несколько.\n"
            "Пусто = весь Берлин.\n\n"
            "Этот выбор ограничивает поиск только выбранными районами.\n"
            "Если хочешь искать везде, но выделять любимые районы — "
            "нажми «⭐ Приоритетные районы».")
    return text, _kb(rows)


def _metro_menu(cfg: dict):
    cur = int((cfg.get("filters") or {}).get("max_walk_min_to_metro") or 0)
    rows: list = []
    pair: list = []
    for v in (0, 5, 10, 15, 20, 30):
        label = "Без ограничения" if v == 0 else f"до {v} мин"
        label = ("✅ " if cur == v else "") + label
        pair.append(_btn(label, f"f|s|metro|{v}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    text = ("🚇 <b>Время до метро</b>\n"
            "Сколько минут пешком до U/S-Bahn допустимо.\n"
            "«Без ограничения» = не учитывать.")
    return text, _kb(rows)


def _chance_menu(cfg: dict):
    cur = str((cfg.get("filters") or {}).get("min_jobcenter_chance") or "any").lower()
    rows = [[_btn(("✅ " if cur == v else "") + f"Шанс {label}",
                  f"f|s|chance|{v}")] for v, label in CHANCE_UI]
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    return "🏛 <b>Минимальный шанс одобрения Jobcenter</b>\nВыбери порог:", _kb(rows)


def _profile_menu(cfg: dict):
    h = int(cfg.get("household_size") or 1)
    lvl = int(cfg.get("wbs_level") or 100)
    rows = [
        [_btn(f"👤 Человек в семье: {h}", "f|profilehh")],
        [_btn(f"📄 Уровень WBS: {lvl}", "f|profilewbs")],
        [_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")],
    ]
    text = (f"👤 <b>Профиль</b>\nСейчас: {h} чел., WBS {lvl}\n"
            "Выбери раздел:")
    return text, _kb(rows)


def _profile_hh_menu(cfg: dict):
    cur = int(cfg.get("household_size") or 1)
    rows = [[_btn(("✅ " if cur == v else "") + f"{v} чел.",
                  f"f|s|hh|{v}")] for v in (1, 2, 3, 4, 5)]
    rows.append([_btn("🔙 Назад", "f|profile"), _btn("🏠 Мой поиск", "f|home")])
    return "👤 <b>Сколько человек в семье</b>\nВыбери вариант:", _kb(rows)


def _profile_wbs_menu(cfg: dict):
    cur = int(cfg.get("wbs_level") or 100)
    rows = [[_btn(("✅ " if cur == v else "") + f"WBS {v}",
                  f"f|s|wbs|{v}")] for v in (100, 140, 160, 180, 220)]
    rows.append([_btn("🔙 Назад", "f|profile"), _btn("🏠 Мой поиск", "f|home")])
    text = (f"📄 <b>Уровень WBS</b>\nСейчас: WBS {cur}.\n"
            f"Поиск покажет квартиры с требованием WBS {cur} и квартиры без WBS.\n"
            "Квартиры с другим уровнем WBS отклоняются.\n"
            "Выбери вариант:")
    return text, _kb(rows)


MENU_BUILDERS = {
    "price": _price_menu,
    "words": _words_menu,
    "size": _size_menu,
    "sizemin": _smin_menu,
    "sizemax": _smax_menu,
    "rooms": _rooms_menu,
    "dist": _dist_menu,
    "prio": _prio_menu,
    "metro": _metro_menu,
    "chance": _chance_menu,
    "near": _near_menu,
    "remind": _remind_menu,
    "profile": _profile_menu,
    "profilehh": _profile_hh_menu,
    "profilewbs": _profile_wbs_menu,
}


MENU_AFTER_SET = {
    "rent": _price_menu,
    "smin": _smin_menu,
    "smax": _smax_menu,
    "metro": _metro_menu,
    "chance": _chance_menu,
    "near": _near_menu,
    "remind": _remind_menu,
    "hh": _profile_hh_menu,
    "wbs": _profile_wbs_menu,
}
