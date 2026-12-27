"""Listing button callbacks: hide/apply marks, apply letter, more pages."""
from __future__ import annotations

import time

from .geo import _to_ads
from .health import _url_alive
from .letters import _send_apply_letter
from .marks import _add_flat_mark, _clear_flat_mark, _key_flat_marked
from .settings import log
from .telegram import tg_call
from .users import user_applied, user_cfg, user_hidden
from .util import _bump_day


async def answer_callback(http, cfg, cb: dict, text: str = "") -> None:
    """Answer a callback query. A Telegram error must not break the update."""
    params = {"callback_query_id": cb.get("id")}
    if text:
        params["text"] = text
    try:
        await tg_call(http, cfg["bot_token"], "answerCallbackQuery", **params)
    except Exception as exc:
        log.debug("answerCallbackQuery failed: %s", exc)


async def _cb_letter(http, cfg, st, cid: int, cb: dict, data: str) -> None:
    """Handle "letter|<key>": send the apply letter for that flat."""
    key = data[7:]
    row = (st.get("listings") or {}).get(key)
    ad = None
    if isinstance(row, dict) and not row.get("removed"):
        ads = _to_ads([row])
        ad = ads[0] if ads else None
    if ad is None:
        await answer_callback(http, cfg, cb, "Квартиры уже нет в списке")
        return
    await answer_callback(http, cfg, cb, "✉️ Письмо готово")
    try:
        await _send_apply_letter(http, user_cfg(st, cfg, cid), cid, ad, st)
    except Exception:
        log.exception("letter send failed")


async def _cb_mark(http, cfg, st, cid: int, cb: dict, data: str):
    """Handle "hide|<key>" and "app|<key>".

    Returns (toast text, message dict to remove the keyboard from).
    """
    toast = ""
    edit_msg = cb.get("message") or {}
    if data.startswith("hide|"):
        key = data[5:]
        row = (st.get("listings") or {}).get(key)
        if row:
            _add_flat_mark(user_hidden(st, cid), key, row, int(time.time()))
            toast = "🙈 Скрыто для тебя"
        else:
            toast = "Квартиры уже нет в списке"
        return toast, edit_msg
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
    return toast, edit_msg
