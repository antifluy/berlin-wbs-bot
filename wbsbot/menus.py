"""Main menu keyboards: home, near, remind, priority, words."""
from __future__ import annotations

import html

from .keywords import DEFAULT_EXCLUDE_KEYWORDS, _custom_stop_words, _keyword_lists
from .ui import DISTRICTS_UI, _btn, _kb
from .users import is_owner, user_paused
from .util import _fold


def _home_kb(st: dict, chat_id=None, cfg: dict | None = None) -> dict:
    paused = user_paused(st, chat_id) if chat_id is not None else bool(st.get("paused"))
    pause = "▶️ Возобновить поиск" if paused else "⏸ Поставить на паузу"
    rows = [
        [_btn(pause, "f|pause")],
        [_btn("⚙️ Изменить критерии", "f|filters"), _btn("⭐ Приоритетные районы", "f|prio")],
        [_btn("📋 Список квартир", "f|list"), _btn("📝 Письмо", "f|apply")],
        [_btn("📊 Статус", "f|status")],
    ]
    if cfg is not None and chat_id is not None and is_owner(st, chat_id, cfg):
        rows.append([_btn("👥 Админ-панель", "adm")])
    return _kb(rows)


def _near_menu(cfg: dict):
    cur = int((cfg.get("filters") or {}).get("near_limit_pct") or 0)
    rows = []
    for v, label in ((0, "Выключено"), (5, "до +5% к цене"),
                     (10, "до +10% к цене"), (15, "до +15% к цене")):
        rows.append([_btn(("✅ " if cur == v else "") + label, f"f|s|near|{v}")])
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    text = ("🔎 <b>«Почти подходит»</b>\n"
            "Бот пришлёт отдельное уведомление, если квартира не проходит только по цене "
            "(в пределах выбранного %) или на ~5 минут дальше от метро.\n"
            "Если потом цена снизится до твоего лимита, придёт обычное уведомление.\n"
            f"Сейчас: {'до +' + str(cur) + '%' if cur else 'выключено'}.")
    return text, _kb(rows)


def _remind_menu(cfg: dict):
    try:
        cur = int(cfg.get("apply_remind_hours", 12))
    except (TypeError, ValueError):
        cur = 12
    rows = []
    for v, label in ((0, "Выключить"), (6, "Через 6 часов"),
                     (12, "Через 12 часов"), (24, "Через 24 часа")):
        rows.append([_btn(("✅ " if cur == v else "") + label, f"f|s|remind|{v}")])
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    text = ("⏰ <b>Напоминание об отклике</b>\n"
            "Если квартира висит N часов, а ты не нажал «✅ Откликнулся», бот напомнит один раз.\n"
            f"Сейчас: {'через ' + str(cur) + ' ч' if cur > 0 else 'выключено'}.")
    return text, _kb(rows)


def _prio_menu(cfg: dict):
    sel = [str(x) for x in ((cfg.get("filters") or {}).get("priority_districts") or [])
           if str(x).strip()]
    rows = []
    for kw, label in DISTRICTS_UI:
        act = kw in sel
        rows.append([_btn(("✅ " if act else "▫️ ") + label, f"f|p|{kw}")])
    if sel:
        rows.append([_btn("🧹 Сбросить приоритет", "f|pclear")])
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    labels = {k: label for k, label in DISTRICTS_UI}
    cur = ", ".join(labels.get(d, d) for d in sel) if sel else "не выбран"
    text = ("⭐ <b>Приоритетные районы</b>\n"
            "Нажми на район, чтобы отметить или снять. Можно выбрать несколько.\n\n"
            "Что даёт приоритет:\n"
            "• квартиры из этих районов приходят со звёздочкой ⭐ рядом с названием;\n"
            "• они идут первыми и не теряются при лимите рассылки;\n"
            "• бот проверяет площадки чаще — примерно раз в минуту.\n\n"
            "Поиск идёт по всем районам: приоритет ничего не исключает.\n"
            "Ограничить поиск конкретными районами можно в «🗺 Районы».\n"
            f"Сейчас: {html.escape(cur)}.")
    return text, _kb(rows)


def _words_menu(cfg: dict):
    req, exc = _keyword_lists(cfg)
    defaults = {_fold(w) for w in DEFAULT_EXCLUDE_KEYWORDS}
    rows: list = []
    pair: list = []
    for i, w in enumerate(req):
        pair.append(_btn(f"❌ {w[:24]}", f"f|kwdel|req|{i}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    for i, w in enumerate(exc):
        if _fold(w) in defaults:
            continue
        pair.append(_btn(f"❌ {w[:24]}", f"f|kwdel|exc|{i}"))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    custom = _custom_stop_words(exc)
    rows.append([_btn("➕ Обязательное слово", "f|kwadd|req")])
    rows.append([_btn("🚫 Стоп-слово", "f|kwadd|exc")])
    if custom:
        rows.append([_btn("🧹 Убрать свои стоп-слова", "f|kwreset")])
    if req:
        rows.append([_btn("🧹 Очистить обязательные", "f|kwclear")])
    rows.append([_btn("🔙 Назад", "f|filters"), _btn("🏠 Мой поиск", "f|home")])
    req_txt = ", ".join(req) if req else "не заданы"
    custom_txt = ", ".join(custom) if custom else "только стандартные"
    lines = [
        "🔤 <b>Слова в объявлении</b>",
        "",
        f"✅ Обязательные: {html.escape(req_txt)}",
        "Квартира придёт, только если в тексте есть хотя бы одно из них.",
        "",
        f"🚫 Стоп-слова: {html.escape(custom_txt)}",
        f"Стандартных стоп-слов: {len(DEFAULT_EXCLUDE_KEYWORDS)} "
        "(WG, обмен, субаренда, студенты, 50+ и др.).",
        "Если в тексте есть стоп-слово, квартира не приходит.",
        "",
        "«➕» — добавить слово: бот попросит написать его сообщением.",
        "«❌» — убрать слово. Регистр и умлауты не важны.",
    ]
    return "\n".join(lines), _kb(rows)
