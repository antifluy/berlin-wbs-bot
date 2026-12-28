"""Inline button callback handlers: dispatcher for callback_query updates."""
from __future__ import annotations

from .admin import _admin_text, split_message
from .callbacks_ads import _cb_letter, _cb_mark, answer_callback
from .callbacks_filters import _handle_filter_cb
from .catalog import _send_catalog_page
from .menu_actions import _show_menu
from .settings import log
from .telegram import send, tg_call
from .ui import _btn, _kb
from .users import _save_tg_user, ensure_subscribed, is_owner


async def _handle_callback(http, cfg, st, cb: dict):
    cid = ((cb.get("message") or {}).get("chat") or {}).get("id")
    data = str(cb.get("data") or "")
    if cid is None:
        await answer_callback(http, cfg, cb)
        return
    _save_tg_user(st, cid, cb.get("from"))
    ensure_subscribed(st, cid)
    if data == "adm":
        await answer_callback(http, cfg, cb)
        if is_owner(st, cid, cfg):
            text = await _admin_text(http, cfg, st)
            kb = _kb([[_btn("🔄 Обновить", "adm")],
                      [_btn("🏠 Мой поиск", "f|home")]])
            parts = split_message(text)
            await _show_menu(http, cfg, cid, parts[0], kb,
                             (cb.get("message") or {}).get("message_id"))
            for chunk in parts[1:]:
                await send(http, cfg, cid, chunk)
        return
    if data.startswith("f|"):
        await answer_callback(http, cfg, cb)
        await _handle_filter_cb(http, cfg, st, cid, data, cb)
        return
    if data.startswith("letter|"):
        await _cb_letter(http, cfg, st, cid, cb, data)
        return
    toast = ""
    edit_msg = None
    if data.startswith("hide|") or data.startswith("app|"):
        toast, edit_msg = await _cb_mark(http, cfg, st, cid, cb, data)
    elif data.startswith("more|"):
        await answer_callback(http, cfg, cb)
        try:
            off = max(0, int(data.split("|", 1)[1]))
        except ValueError as exc:
            log.debug("more: bad offset in %r: %s", data, exc)
            off = 0
        await _send_catalog_page(http, cfg, st, cid, off, 5)
        return
    await answer_callback(http, cfg, cb, toast)
    if edit_msg and edit_msg.get("message_id"):
        try:
            await tg_call(http, cfg["bot_token"], "editMessageReplyMarkup",
                          chat_id=cid, message_id=edit_msg["message_id"],
                          reply_markup={"inline_keyboard": []})
        except Exception as exc:
            log.debug("editMessageReplyMarkup failed: %s", exc)
