"""Telegram update handling and long polling."""
from __future__ import annotations

import html
import json
import portals
import re
import time

from .admin import _admin_text, split_message
from .callbacks import _handle_callback
from .commands import cmd_limit, cmd_list, cmd_set, cmd_status, cmd_wbs
from .keywords import _save_keywords, _search_text
from .letters import cmd_apply
from .menu_actions import _show_menu
from .menus import _home_kb, _words_menu
from .menus_filters import _filters_menu
from .settings import HELP, log
from .telegram import send, tg_call
from .ui import BTN_APPLY, BTN_FILTERS, BTN_HELP, BTN_HOME, BTN_LIST, BTN_STATUS, REMOVE_KEYBOARD, _btn, _kb
from .users import _save_tg_user, ensure_subscribed, is_owner, save_user_value, set_user_paused, user_cfg
from .util import _real_seen_count


async def handle_update(http, cfg, st, upd: dict) -> bool:
    cb = upd.get("callback_query")
    if cb:
        await _handle_callback(http, cfg, st, cb)
        return False
    msg = upd.get("message")
    if not msg:
        return False
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    ucfg = user_cfg(st, cfg, chat_id)
    user = st.setdefault("users", {}).setdefault(str(chat_id), {})
    _save_tg_user(st, chat_id, msg.get("from"))
    if int(user.get("kb_v") or 0) < 2:
        guess = (text.split()[0] if text else "").split("@")[0].lower()
        if guess != "/start":
            await send(http, cfg, chat_id,
                       "Нижние кнопки убраны. Меню — в синей кнопке «Меню» рядом с полем ввода.",
                       reply_markup=REMOVE_KEYBOARD)
        user["kb_v"] = 2
    ensure_subscribed(st, chat_id)
    if text == BTN_HOME:
        await _show_menu(http, ucfg, chat_id, _search_text(ucfg, st, chat_id),
                         _home_kb(st, chat_id, ucfg))
        return False
    if text == BTN_FILTERS:
        t, kb = _filters_menu(ucfg)
        await _show_menu(http, ucfg, chat_id, t, kb)
        return False
    if text == BTN_LIST:
        await cmd_list(http, ucfg, chat_id, st, "")
        return False
    if text == BTN_APPLY:
        await cmd_apply(http, ucfg, chat_id, st, "")
        return False
    if text == BTN_STATUS:
        await cmd_status(http, ucfg, chat_id, st)
        return False
    if text == BTN_HELP:
        await send(http, ucfg, chat_id, HELP)
        return False
    pend = user.get("await_kw") if isinstance(user, dict) else None
    if isinstance(pend, dict) and text and not text.startswith("/"):
        user.pop("await_kw", None)
        if int(time.time()) - int(pend.get("ts") or 0) <= 900:
            kind = pend.get("kind")
            if kind in ("require", "exclude"):
                if re.fullmatch(r"(отмена|cancel|-|нет)", text.strip(), flags=re.I):
                    t, kb = _words_menu(ucfg)
                    await _show_menu(http, ucfg, chat_id, t, kb)
                    return False
                key = ("filters.require_keywords" if kind == "require"
                       else "filters.exclude_keywords")
                all_words, new = _save_keywords(ucfg, text, kind)
                save_user_value(st, chat_id, ucfg, key, all_words)
                if new:
                    note = ("✅ Добавлено: " + ", ".join(new[:8])
                            + (f" и ещё {len(new) - 8}" if len(new) > 8 else ""))
                else:
                    note = "Такие слова уже есть."
                t, kb = _words_menu(ucfg)
                await _show_menu(http, ucfg, chat_id, note + "\n\n" + t, kb)
                return False
    if not text.startswith("/"):
        return False
    user.pop("await_kw", None)
    cmd, _, rest = text.partition(" ")
    cmd = cmd.split("@")[0].lower()
    force = False
    if cmd != "/stop":
        ensure_subscribed(st, chat_id)

    if cmd == "/start":
        st.setdefault("users", {}).setdefault(str(chat_id), {}).pop("unsubscribed", None)
        if chat_id not in st["subs"]:
            st["subs"].append(chat_id)
        if not st.get("owner_id"):
            st["owner_id"] = int(chat_id)
        await send(http, cfg, chat_id,
                   "Подписал. Бот работает постоянно и отвечает за несколько секунд.\n"
                   "Новые квартиры приходят сюда автоматически.\n"
                   "Меню — в синей кнопке «Меню» рядом с полем ввода: «🏠 Мой поиск», "
                   "«⚙️ Фильтры», «📋 Список квартир», «📝 Письмо», «📊 Статус», «❓ Помощь».\n\n" + HELP,
                   reply_markup=REMOVE_KEYBOARD)
        await _show_menu(http, ucfg, chat_id, _search_text(ucfg, st, chat_id),
                         _home_kb(st, chat_id, ucfg))
    elif cmd == "/menu":
        await _show_menu(http, ucfg, chat_id, _search_text(ucfg, st, chat_id),
                         _home_kb(st, chat_id, ucfg))
    elif cmd == "/stop":
        st["subs"] = [c for c in st["subs"] if c != chat_id]
        st.setdefault("users", {}).setdefault(str(chat_id), {})["unsubscribed"] = True
        await send(http, cfg, chat_id, "Отписал. Вернёшься — /start.")
    elif cmd == "/pause":
        set_user_paused(st, chat_id, True)
        await send(http, ucfg, chat_id, "Пауза. Тебе новые квартиры не приходят, у других поиск идёт.")
    elif cmd == "/resume":
        set_user_paused(st, chat_id, False)
        await send(http, ucfg, chat_id, "Погнали.")
    elif cmd == "/now":
        force = True
        await send(http, cfg, chat_id, "Проверяю сейчас.")
    elif cmd == "/list":
        await cmd_list(http, ucfg, chat_id, st, rest)
    elif cmd == "/wbs":
        await cmd_wbs(http, ucfg, chat_id)
    elif cmd == "/limit":
        await cmd_limit(http, ucfg, chat_id)
    elif cmd == "/apply":
        await cmd_apply(http, ucfg, chat_id, st, rest)
    elif cmd == "/status":
        await cmd_status(http, ucfg, chat_id, st)
    elif cmd == "/filters":
        t, kb = _filters_menu(ucfg)
        await _show_menu(http, ucfg, chat_id, t, kb)
    elif cmd == "/sources":
        await send(http, cfg, chat_id, "<pre>" + html.escape(
            json.dumps(cfg["sources"], indent=2, ensure_ascii=False)) + "</pre>")
    elif cmd == "/portals":
        rows = []
        for name in portals.names():
            p = portals.get(name)
            if not p.get("enabled"):
                rows.append(f"выкл  {name}")
                continue
            stat = (st.get("portal_stats") or {}).get(name) or {}
            status = stat.get("status") or ("—" if not stat else "?")
            tail = f" · {stat.get('count', 0)} шт · {status}" if stat else ""
            u = stat.get("url") or ""
            if u:
                path = "/" + u.split("/", 3)[-1] if u.count("/") >= 3 else u
                tail += f" · {path[:44]}"
            if stat.get("error") and status != "ok":
                tail += f"\n     {stat['error']}"
            rows.append(f"вкл   {name}{tail}")
        pending = st.get("portal_toggles") or {}
        if pending:
            rows.append("")
            rows.append("ждёт применения: " + ", ".join(
                f"{k}={'on' if v else 'off'}" for k, v in pending.items()))
        await send(http, cfg, chat_id, "<pre>" + html.escape("\n".join(rows)) + "</pre>")
    elif cmd == "/portal":
        if not is_owner(st, chat_id, cfg):
            await send(http, cfg, chat_id,
                       "Площадки застройщиков — общая настройка, её меняет только владелец.\n"
                       "Статус покажет /portals.")
            return False
        parts = rest.split()
        verb = parts[1].lower() if len(parts) == 2 else ""
        if len(parts) != 2 or verb not in ("on", "off", "вкл", "выкл", "reset"):
            await send(http, cfg, chat_id,
                       "Формат: /portal degewo on | off | reset\n"
                       "reset сбрасывает запомненный рабочий URL")
            return False
        name = parts[0]
        if not portals.toggle_intent(name, False):
            await send(http, cfg, chat_id, "нет такого портала")
            return False
        if verb == "reset":
            st.get("portal_urls", {}).pop(name, None)
            st.get("portal_stats", {}).pop(name, None)
            await send(http, cfg, chat_id,
                       f"{name}: кеш URL и статус сброшены")
            return False
        flag = verb in ("on", "вкл")
        st.setdefault("portal_toggles", {})[name] = flag
        await send(http, cfg, chat_id,
                   f"{name} → {'вкл' if flag else 'выкл'}, применится в следующем прогоне")
    elif cmd == "/stats":
        last = int(st.get("last_run") or 0)
        when = (time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(last))
                if last else "ещё не было")
        enabled = portals.enabled_names()
        pstats = st.get("portal_stats") or {}
        ok = sum(1 for n in enabled
                 if (pstats.get(n) or {}).get("status") == "ok")
        ka = st.get("ka_filter_stats") or {}
        ka_labels = (("short_term", "краткосрочные"), ("swap", "обмен"),
                     ("furnished", "меблированные"), ("wg", "WG/комната"),
                     ("jobcenter", "не для Jobcenter"),
                     ("advertiser", "не частник/застройщик"), ("wbs", "WBS"),
                     ("not_berlin", "не из Берлина"))
        ka_rej = [f"{label} {int(ka.get(k) or 0)}"
                  for k, label in ka_labels if int(ka.get(k) or 0)]
        ka_txt = (f"Kleinanzeigen: карточек {int(ka.get('cards') or 0)}, "
                  f"прошло {int(ka.get('kept') or 0)}, "
                  f"отсеяно {int(ka.get('rejected') or 0)}")
        if ka_rej:
            ka_txt += "\n  " + ", ".join(ka_rej)
        if int(ka.get("detail_checked") or 0):
            ka_txt += f"\n  описаний проверено: {int(ka['detail_checked'])}"
        fs = st.get("filter_stats") or {}
        counts = fs.get("counts") or {}
        flt_labels = (("not_berlin", "не из Берлина"), ("price", "цена"),
                      ("size", "площадь"), ("rooms", "комнаты"), ("wg", "WG"),
                      ("keyword", "стоп-слова"), ("district", "район"),
                      ("metro", "метро"), ("wbs", "WBS"),
                      ("jobcenter", "шанс Jobcenter"), ("duplicate", "дубли"),
                      ("gone", "уже снято с сайта"))
        flt_rej = [f"{label} {int(counts.get(k) or 0)}"
                   for k, label in flt_labels if int(counts.get(k) or 0)]
        flt_txt = "Фильтры (последний цикл): " + (
            ", ".join(flt_rej) if flt_rej else "отсева не было")
        await send(http, cfg, chat_id,
                   f"в базе: {_real_seen_count(st)} объявлений\n"
                   f"подписчиков: {len(st['subs'])}\n"
                   f"площадок вкл: {len(enabled)}, ok: {ok}\n"
                   f"последний прогон: {when}\n\n"
                   f"{ka_txt}\n{flt_txt}")
    elif cmd == "/admin":
        if not is_owner(st, chat_id, cfg):
            await send(http, cfg, chat_id, "Админ-панель доступна только владельцу.")
            return False
        text = await _admin_text(http, cfg, st)
        kb = _kb([[_btn("🔄 Обновить", "adm")],
                  [_btn("🏠 Мой поиск", "f|home")]])
        parts = split_message(text)
        await _show_menu(http, cfg, chat_id, parts[0], kb)
        for chunk in parts[1:]:
            await send(http, cfg, chat_id, chunk)
    elif cmd == "/set":
        await cmd_set(http, cfg, chat_id, rest, st)
    else:
        await send(http, ucfg, chat_id, HELP)
    return force


async def poll_updates(http, cfg, st, wait: int = 0) -> bool:
    params = {"offset": st.get("offset", 0), "timeout": wait,
              "allowed_updates": ["message", "callback_query"]}
    try:
        updates = await tg_call(http, cfg["bot_token"], "getUpdates",
                                _timeout=wait + 30, **params)
    except Exception as exc:
        log.warning("getUpdates: %s", exc)
        return False
    force = False
    for upd in updates:
        st["offset"] = upd["update_id"] + 1
        try:
            if await handle_update(http, cfg, st, upd):
                force = True
        except Exception:
            log.exception("handler failed")
    return force
