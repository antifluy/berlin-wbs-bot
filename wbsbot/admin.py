"""Admin panel text with subscribers."""
from __future__ import annotations

import html

from .settings import log
from .telegram import tg_call
from .users import is_owner, user_paused


def split_message(text: str, limit: int = 3800) -> list[str]:
    """Split a long HTML text into Telegram-sized messages on line breaks."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    cur = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if not cur:
            cur = line
        elif len(cur) + 1 + len(line) <= limit:
            cur += "\n" + line
        else:
            chunks.append(cur)
            cur = line
    if cur:
        chunks.append(cur)
    return chunks


async def _admin_text(http, cfg, st) -> str:
    subs: list[int] = []
    for c in st.get("subs") or []:
        try:
            subs.append(int(c))
        except (TypeError, ValueError) as exc:
            log.debug("admin: skip non-numeric subscriber %r: %s", c, exc)
    users = st.get("users") or {}
    sub_set = set(subs)
    order = [str(c) for c in subs]
    for uid in users:
        if uid not in order:
            order.append(str(uid))
    lines = ["👥 <b>Админ-панель</b>",
             f"Подписчиков: {len(subs)} · всего пользователей: {len(users)}"]
    for i, uid in enumerate(order, 1):
        u = users.get(uid) if isinstance(users.get(uid), dict) else {}
        tg = u.get("tg") if isinstance(u.get("tg"), dict) else {}
        if not tg.get("username") and not tg.get("first_name"):
            try:
                chat = await tg_call(http, cfg["bot_token"], "getChat",
                                     chat_id=int(uid))
                tg = {"username": str(chat.get("username") or ""),
                      "first_name": str(chat.get("first_name") or ""),
                      "last_name": str(chat.get("last_name") or "")}
                node = users.setdefault(uid, {})
                if isinstance(node, dict):
                    node["tg"] = tg
            except Exception as exc:
                log.info("getChat failed: %s", str(exc)[:80])
                tg = tg if isinstance(tg, dict) else {}
        name = " ".join(x for x in (tg.get("first_name"), tg.get("last_name")) if x)
        uname = ("@" + str(tg.get("username")) if tg.get("username")
                 else "без username")
        try:
            cid = int(uid)
        except (TypeError, ValueError):
            cid = 0
        if cid in sub_set:
            status = "на паузе" if user_paused(st, cid) else "подписан"
        elif u.get("unsubscribed"):
            status = "отписался"
        else:
            status = "не подписан — нажми /start в боте"
        role = "владелец, " if is_owner(st, cid, cfg) else ""
        lines.append("")
        lines.append(f"{i}. <b>{html.escape(name or 'Без имени')}</b> — "
                     f"{html.escape(uname)}")
        lines.append(f"    ID: <code>{html.escape(str(uid))}</code> · {role}{status}")
    return "\n".join(lines)
