"""Telegram API calls, message sending and the outbox queue."""
from __future__ import annotations

import asyncio
import time

from .marks import _key_flat_marked
from .settings import OUTBOX_DRAIN_MAX, OUTBOX_MAX, OUTBOX_MAX_TRIES, OUTBOX_TTL, log
from .ui import _page_keyboard


async def tg_call(http, token: str, method: str, _timeout: float = 45, **params):
    url = f"https://api.telegram.org/bot{token}/{method}"
    for attempt in range(4):
        r = await http.post(url, json=params, timeout=_timeout)
        if r.status_code == 429:
            retry = (r.json().get("parameters") or {}).get("retry_after", 3)
            await asyncio.sleep(retry)
            continue
        if r.status_code >= 500:
            await asyncio.sleep(2 + attempt * 2)
            continue
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"{method}: {data.get('description')}")
        return data["result"]
    raise RuntimeError(f"{method}: retries exhausted")


async def send_status(http, cfg, chat_id: int, text: str,
                      reply_markup: dict | None = None) -> str:
    """Send a Telegram message. Returns "ok", "retry" (temporary failure)
    or "drop" (Telegram rejected the chat/message, do not retry)."""
    url = f"https://api.telegram.org/bot{cfg['bot_token']}/sendMessage"
    params = dict(chat_id=chat_id, text=text, parse_mode="HTML",
                  disable_web_page_preview=False)
    if reply_markup:
        params["reply_markup"] = reply_markup
    last = ""
    for attempt in range(4):
        try:
            r = await http.post(url, json=params, timeout=45)
        except Exception as exc:
            last = type(exc).__name__
            await asyncio.sleep(1 + attempt * 2)
            continue
        if r.status_code == 429:
            try:
                retry = int((r.json().get("parameters") or {}).get("retry_after", 3))
            except Exception:
                retry = 3
            await asyncio.sleep(max(1, min(retry, 30)))
            last = "429"
            continue
        if r.status_code >= 500:
            last = f"HTTP {r.status_code}"
            await asyncio.sleep(1 + attempt * 2)
            continue
        try:
            data = r.json()
        except Exception:
            return "retry"
        if data.get("ok"):
            return "ok"
        desc = str(data.get("description") or "")
        log.warning("send rejected: %s", desc[:160])
        if 400 <= r.status_code < 500:
            return "drop"
        last = desc[:120]
        await asyncio.sleep(1 + attempt * 2)
    log.warning("send failed: %s", last)
    return "retry"


async def send(http, cfg, chat_id: int, text: str, reply_markup: dict | None = None):
    return (await send_status(http, cfg, chat_id, text, reply_markup)) == "ok"


def _outbox_list(st: dict) -> list:
    q = st.get("outbox")
    if not isinstance(q, list):
        q = []
        st["outbox"] = q
    return q


def _queue_message(st: dict, cid, text: str, key: str | None = None,
                   kind: str = "", prio: bool = False) -> bool:
    """Keep an undelivered alert in state so a later cycle sends it again."""
    q = _outbox_list(st)
    now = int(time.time())
    for it in q:
        if (isinstance(it, dict) and it.get("cid") == cid
                and it.get("text") == text and it.get("kind") == kind):
            return True
    if len(q) >= OUTBOX_MAX:
        q[:] = [it for it in q
                if isinstance(it, dict) and now - int(it.get("ts") or 0) <= OUTBOX_TTL]
    if len(q) >= OUTBOX_MAX:
        q.pop(0)
    q.append({"cid": int(cid), "text": text, "key": key or "",
              "kind": kind, "prio": bool(prio), "ts": now, "tries": 0})
    return True


async def send_or_queue(http, cfg, st: dict, cid, text: str,
                        key: str | None = None, kind: str = "",
                        prio: bool = False, dl=None) -> bool:
    """Send now; on a temporary error keep the alert in the outbox.
    Returns True only when Telegram confirmed delivery."""
    if dl is not None and dl.expired():
        _queue_message(st, cid, text, key, kind, prio)
        return False
    markup = _page_keyboard([key], chat_id=cid, st=st) if key else None
    res = await send_status(http, cfg, cid, text, markup)
    if res == "ok":
        return True
    if res == "retry":
        _queue_message(st, cid, text, key, kind, prio)
    return False


async def drain_outbox(http, cfg, st: dict, dl) -> int:
    """Deliver alerts kept from earlier cycles when Telegram is reachable."""
    q = _outbox_list(st)
    if not q:
        return 0
    now = int(time.time())
    sent = 0
    keep: list = []
    stop = False
    for item in q:
        if not isinstance(item, dict):
            continue
        cid = item.get("cid")
        text = str(item.get("text") or "")
        ts = int(item.get("ts") or 0)
        tries = int(item.get("tries") or 0)
        if not cid or not text or now - ts > OUTBOX_TTL or tries >= OUTBOX_MAX_TRIES:
            continue
        if stop or dl.expired() or sent >= OUTBOX_DRAIN_MAX:
            keep.append(item)
            continue
        key = str(item.get("key") or "") or None
        if key and (_key_flat_marked(st, cid, key, "hidden_by_user")
                    or _key_flat_marked(st, cid, key, "applied_by_user")):
            log.info("outbox skipped %s: flat is marked", item.get("kind"))
            continue
        markup = _page_keyboard([key], chat_id=cid, st=st) if key else None
        res = await send_status(http, cfg, int(cid), text, markup)
        if res == "ok":
            sent += 1
            await asyncio.sleep(0.3)
        elif res == "drop":
            log.warning("outbox dropped %s", item.get("kind"))
        else:
            item["tries"] = tries + 1
            keep.append(item)
            stop = True
    st["outbox"] = keep
    if sent or keep:
        log.info("outbox: delivered %d, left %d", sent, len(keep))
    return sent
