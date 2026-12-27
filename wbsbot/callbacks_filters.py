"""Filter and menu button callbacks (data starting with "f|")."""
from __future__ import annotations

import time

from .catalog import _send_catalog_page
from .commands import cmd_status
from .keywords import DEFAULT_EXCLUDE_KEYWORDS, _search_text
from .letters import cmd_apply
from .menu_actions import _show_menu
from .menus import _home_kb, _prio_menu, _words_menu
from .menus_filters import MENU_AFTER_SET, MENU_BUILDERS, _dist_menu, _filters_menu, _rooms_menu
from .settings import SETTABLE, coerce, log
from .ui import UI_KEYS, _btn, _kb
from .users import save_user_value, set_user_paused, user_cfg, user_paused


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
        except (ValueError, IndexError) as exc:
            log.debug("kwdel: bad index %r: %s", idx, exc)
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
