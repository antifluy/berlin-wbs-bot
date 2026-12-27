"""Inline button callback handlers."""
from __future__ import annotations

import time

from .admin import _admin_text
from .catalog import _send_catalog_page
from .commands import cmd_status
from .geo import _to_ads
from .health import _url_alive
from .keywords import DEFAULT_EXCLUDE_KEYWORDS, _search_text
from .letters import _send_apply_letter, cmd_apply
from .marks import _add_flat_mark, _clear_flat_mark, _key_flat_marked
from .menu_actions import _show_menu
from .menus import _home_kb, _prio_menu, _words_menu
from .menus_filters import MENU_AFTER_SET, MENU_BUILDERS, _dist_menu, _filters_menu, _rooms_menu
from .settings import SETTABLE, coerce, log
from .telegram import tg_call
from .ui import UI_KEYS, _btn, _kb
from .users import _save_tg_user, ensure_subscribed, is_owner, save_user_value, set_user_paused, user_applied, user_cfg, user_hidden, user_paused
from .util import _bump_day


async def _handle_filter_cb(http, cfg, st, cid: int, data: str, cb: dict):
    msg = cb.get("message") or {}
    mid = msg.get("message_id")
    parts = data.split("|")
    action = parts[1] if len(parts) > 1 else ""
    ucfg = user_cfg(st, cfg, cid)
    f = ucfg.setdefault("filters", {})
    if action == "home":
        await _show_menu(http, ucfg, cid, _search_text(ucfg, st, cid), _home_kb(st, cid, ucfg), mid)
        return
    if action == "filters":
        text, kb = _filters_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "pause":
        set_user_paused(st, cid, not user_paused(st, cid))
        await _show_menu(http, ucfg, cid, _search_text(ucfg, st, cid), _home_kb(st, cid, ucfg), mid)
        return
    if action == "list":
        await _send_catalog_page(http, ucfg, st, cid, 0, 5)
        return
    if action == "status":
        await cmd_status(http, ucfg, cid, st)
        return
    if action == "apply":
        await cmd_apply(http, ucfg, cid, st, "")
        return
    if action == "s" and len(parts) >= 4:
        alias = parts[2]
        raw = "|".join(parts[3:])
        key = UI_KEYS.get(alias)
        kind = SETTABLE.get(key) if key else None
        if key and kind:
            try:
                save_user_value(st, cid, ucfg, key, coerce(raw, kind))
            except Exception as exc:
                log.warning("menu set %s: %s", key, exc)
        builder = MENU_AFTER_SET.get(alias)
        if builder:
            text, kb = builder(ucfg)
            await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "rooms" and len(parts) >= 4:
        try:
            save_user_value(st, cid, ucfg, "filters.min_rooms", coerce(parts[2], float))
            save_user_value(st, cid, ucfg, "filters.max_rooms", coerce(parts[3], float))
        except Exception as exc:
            log.warning("menu rooms: %s", exc)
        text, kb = _rooms_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "d" and len(parts) >= 3:
        kw = parts[2]
        cur = [str(x) for x in (f.get("districts") or []) if str(x).strip()]
        if kw in cur:
            cur.remove(kw)
        else:
            cur.append(kw)
        save_user_value(st, cid, ucfg, "filters.districts", cur)
        text, kb = _dist_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "distclear":
        save_user_value(st, cid, ucfg, "filters.districts", [])
        text, kb = _dist_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "p" and len(parts) >= 3:
        kw = parts[2]
        cur = [str(x) for x in (f.get("priority_districts") or []) if str(x).strip()]
        if kw in cur:
            cur.remove(kw)
        else:
            cur.append(kw)
        save_user_value(st, cid, ucfg, "filters.priority_districts", cur)
        text, kb = _prio_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "pclear":
        save_user_value(st, cid, ucfg, "filters.priority_districts", [])
        text, kb = _prio_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "kwadd" and len(parts) >= 3:
        kind = "require" if parts[2] == "req" else "exclude"
        node = st.setdefault("users", {}).setdefault(str(cid), {})
        node["await_kw"] = {"kind": kind, "ts": int(time.time())}
        title = "обязательные слова" if kind == "require" else "стоп-слова"
        note = ("Квартира придёт, если в тексте есть хотя бы одно из этих слов."
                if kind == "require" else
                "Квартира не придёт, если в тексте есть любое из этих слов.")
        text = (f"🔤 <b>Добавить {title}</b>\n\n"
                "Напиши слово или несколько слов через запятую.\n"
                f"{note}\n\nНапример: Balkon, Aufzug, Einbauküche")
        kb = _kb([[_btn("❌ Отмена", "f|kwcancel")]])
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "kwcancel":
        st.setdefault("users", {}).setdefault(str(cid), {}).pop("await_kw", None)
        text, kb = _words_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "kwdel" and len(parts) >= 4:
        kind, idx = parts[2], parts[3]
        key = "filters.require_keywords" if kind == "req" else "filters.exclude_keywords"
        cur = [str(x) for x in (f.get(key.split(".", 1)[1]) or [])
               if str(x).strip()]
        try:
            cur.pop(int(idx))
        except (ValueError, IndexError):
            pass
        save_user_value(st, cid, ucfg, key, cur)
        text, kb = _words_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "kwreset":
        save_user_value(st, cid, ucfg, "filters.exclude_keywords",
                        list(DEFAULT_EXCLUDE_KEYWORDS))
        text, kb = _words_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    if action == "kwclear":
        save_user_value(st, cid, ucfg, "filters.require_keywords", [])
        text, kb = _words_menu(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)
        return
    builder = MENU_BUILDERS.get(action)
    if builder:
        text, kb = builder(ucfg)
        await _show_menu(http, ucfg, cid, text, kb, mid)


async def _handle_callback(http, cfg, st, cb: dict):
    cid = ((cb.get("message") or {}).get("chat") or {}).get("id")
    data = str(cb.get("data") or "")
    if cid is None:
        try:
            await tg_call(http, cfg["bot_token"], "answerCallbackQuery",
                          callback_query_id=cb.get("id"))
        except Exception:
            pass
        return
    _save_tg_user(st, cid, cb.get("from"))
    ensure_subscribed(st, cid)
    if data == "adm":
        try:
            await tg_call(http, cfg["bot_token"], "answerCallbackQuery",
                          callback_query_id=cb.get("id"))
        except Exception:
            pass
        if is_owner(st, cid, cfg):
            text = await _admin_text(http, cfg, st)
            kb = _kb([[_btn("🔄 Обновить", "adm")],
                      [_btn("🏠 Мой поиск", "f|home")]])
            await _show_menu(http, cfg, cid, text, kb,
                             (cb.get("message") or {}).get("message_id"))
        return
    if data.startswith("f|"):
        try:
            await tg_call(http, cfg["bot_token"], "answerCallbackQuery",
                          callback_query_id=cb.get("id"))
        except Exception:
            pass
        await _handle_filter_cb(http, cfg, st, cid, data, cb)
        return
    if data.startswith("letter|"):
        key = data[7:]
        row = (st.get("listings") or {}).get(key)
        ad = None
        if isinstance(row, dict) and not row.get("removed"):
            ads = _to_ads([row])
            ad = ads[0] if ads else None
        if ad is None:
            try:
                await tg_call(http, cfg["bot_token"], "answerCallbackQuery",
                              callback_query_id=cb.get("id"),
                              text="Квартиры уже нет в списке")
            except Exception:
                pass
            return
        try:
            await tg_call(http, cfg["bot_token"], "answerCallbackQuery",
                          callback_query_id=cb.get("id"), text="✉️ Письмо готово")
        except Exception:
            pass
        try:
            await _send_apply_letter(http, user_cfg(st, cfg, cid), cid, ad, st)
        except Exception:
            log.exception("letter send failed")
        return
    toast = ""
    edit_msg = None
    if data.startswith("hide|"):
        key = data[5:]
        row = (st.get("listings") or {}).get(key)
        if row:
            _add_flat_mark(user_hidden(st, cid), key, row, int(time.time()))
            toast = "🙈 Скрыто для тебя"
        else:
            toast = "Квартиры уже нет в списке"
        edit_msg = cb.get("message") or {}
    elif data.startswith("app|"):
        key = data[4:]
        row = (st.get("listings") or {}).get(key)
        applied = user_applied(st, cid)
        was = _key_flat_marked(st, cid, key, "applied_by_user")
        gone = bool(isinstance(row, dict) and row.get("removed"))
        if isinstance(row, dict) and not was and not gone:
            alive = await _url_alive(http, row)
            if alive is False:
                gone = True
                row["removed"] = int(time.time())
                row["alive_ts"] = 0
                _bump_day(st, "removed", 1)
                log.info("listing gone on apply click: %s", row.get("url"))
        if gone:
            toast = "🔴 Объявление уже снято с сайта"
        elif row or was:
            if was:
                _clear_flat_mark(st, applied, key, row)
                toast = "↩️ Отметка снята"
            else:
                _add_flat_mark(applied, key, row, int(time.time()))
                if isinstance(row, dict):
                    row["alive_ts"] = int(time.time())
                toast = "✅ Откликнулся"
        else:
            toast = "Квартиры уже нет в списке"
        edit_msg = cb.get("message") or {}
    elif data.startswith("more|"):
        try:
            await tg_call(http, cfg["bot_token"], "answerCallbackQuery",
                          callback_query_id=cb.get("id"))
        except Exception:
            pass
        try:
            off = max(0, int(data.split("|", 1)[1]))
        except ValueError:
            off = 0
        await _send_catalog_page(http, cfg, st, cid, off, 5)
        return
    try:
        params = {"callback_query_id": cb.get("id")}
        if toast:
            params["text"] = toast
        await tg_call(http, cfg["bot_token"], "answerCallbackQuery", **params)
    except Exception:
        pass
    if edit_msg and edit_msg.get("message_id"):
        try:
            await tg_call(http, cfg["bot_token"], "editMessageReplyMarkup",
                          chat_id=cid, message_id=edit_msg["message_id"],
                          reply_markup={"inline_keyboard": []})
        except Exception:
            pass
