"""Opening menus and registering bot commands."""
from __future__ import annotations

from .settings import log
from .telegram import tg_call
from .ui import BOT_COMMANDS


async def _show_menu(http, cfg, chat_id: int, text: str, kb: dict | None = None,
                     message_id: int | None = None):
    params = dict(chat_id=chat_id, text=text, parse_mode="HTML",
                  disable_web_page_preview=True)
    if kb is not None:
        params["reply_markup"] = kb
    if message_id:
        try:
            await tg_call(http, cfg["bot_token"], "editMessageText",
                          message_id=message_id, **params)
            return
        except Exception as exc:
            if "not modified" in str(exc).lower():
                return
    try:
        await tg_call(http, cfg["bot_token"], "sendMessage", **params)
    except Exception as exc:
        log.warning("menu send failed: %s", exc)


async def register_commands(http, cfg):
    try:
        await tg_call(http, cfg["bot_token"], "setMyCommands",
                      commands=[{"command": c, "description": d}
                                for c, d in BOT_COMMANDS])
    except Exception as exc:
        log.info("setMyCommands failed: %s", str(exc)[:80])
    try:
        await tg_call(http, cfg["bot_token"], "setChatMenuButton",
                      menu_button={"type": "commands"})
    except Exception as exc:
        log.info("setChatMenuButton failed: %s", str(exc)[:80])
