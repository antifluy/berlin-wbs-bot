"""Daily digest and reminders."""
from __future__ import annotations

from datetime import datetime
import asyncio
import html
import time

from .catalog import _catalog_chunks, _user_catalog
from .geo import _to_ads
from .marks import _key_flat_marked, _row_flat_marked
from .render import render
from .settings import BERLIN_TZ, log
from .telegram import send
from .ui import _page_keyboard
from .users import user_cfg, user_paused, user_reminded
from .util import _num_fmt


async def send_digest(http, cfg, st) -> int:
    """Send the found-flat list to each subscriber once after the first scan."""
    st["ibw_digest_sent"] = True
    n = 0
    for chat_id in list(st.get("subs") or []):
        ucfg = user_cfg(st, cfg, chat_id)
        all_rows = _user_catalog(st, ucfg, chat_id)
        if not all_rows:
            continue
        rows = all_rows[:50]
        head = (f"Первый полный скан завершён. Под твои фильтры подходит: "
                f"{len(all_rows)}. Показываю последние {len(rows)}.")
        chunks = _catalog_chunks(ucfg, rows, head)
        for text, keys in chunks:
            await send(http, cfg, chat_id, text,
                       reply_markup=_page_keyboard(keys, chat_id=chat_id, st=st))
            await asyncio.sleep(0.4)
            n += 1
    return n


async def maybe_send_reminders(http, cfg, st) -> int:
    """One reminder per user and flat when it is still available and the user
    has not marked it as applied."""
    now = int(time.time())
    cat = st.get("listings") or {}
    n = 0
    for cid in list(st.get("subs") or []):
        if user_paused(st, cid):
            continue
        ucfg = user_cfg(st, cfg, cid)
        try:
            hours = float(ucfg.get("apply_remind_hours", 12))
        except (TypeError, ValueError):
            hours = 12.0
        if hours <= 0:
            continue
        reminded = user_reminded(st, cid)
        for old in list(reminded):
            if old not in cat or now - int(reminded.get(old) or 0) > 30 * 86400:
                reminded.pop(old, None)
        rows = _user_catalog(st, ucfg, cid, 200)
        sent_here = 0
        for r in rows:
            if sent_here >= 5:
                break
            key = str(r.get("key") or "")
            if (not key or key in reminded
                    or _key_flat_marked(st, cid, key, "applied_by_user")):
                continue
            added = int(r.get("added") or r.get("ts") or 0)
            if not added or now - added < hours * 3600:
                continue
            ads = _to_ads([r])
            if not ads:
                continue
            text = ("⏰ <b>Напоминание:</b> квартира ещё в списке, а ты не отметил заявку.\n\n"
                    + render(ads[0], cfg=ucfg))
            ok = await send(http, cfg, cid, text,
                            reply_markup=_page_keyboard([key], chat_id=cid, st=st))
            if not ok:
                continue
            reminded[key] = now
            sent_here += 1
            n += 1
            await asyncio.sleep(0.4)
    if n:
        log.info("apply reminders sent: %d", n)
    return n


async def maybe_send_daily(http, cfg, st) -> int:
    """Once a day after daily_summary_hour (Berlin time) send a short summary."""
    now = datetime.now(BERLIN_TZ)
    day = now.strftime("%Y-%m-%d")
    subs = list(st.get("subs") or [])
    if not subs:
        return 0
    ds = (st.get("day_stats") or {}).get(day) or {}
    start_ts = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    n = 0
    for chat_id in subs:
        ucfg = user_cfg(st, cfg, chat_id)
        try:
            hour = int(ucfg.get("daily_summary_hour", 20))
        except (TypeError, ValueError):
            hour = 18
        if hour < 0 or now.hour < hour:
            continue
        unode = st.setdefault("users", {}).setdefault(str(chat_id), {})
        if unode.get("summary_day") == day:
            continue
        active = _user_catalog(st, ucfg, chat_id)
        lines = [
            f"📊 <b>Итог дня</b> ({now.strftime('%d.%m')})",
            f"Новых квартир: {int(ds.get('new') or 0)}",
            f"Сейчас в базе под твои фильтры: {len(active)}",
        ]
        fresh = sorted([r for r in active if (r.get("ts") or 0) >= start_ts
                        and not _row_flat_marked(st, chat_id, r,
                                                 "applied_by_user")],
                       key=lambda r: r.get("ts") or 0, reverse=True)[:3]
        if fresh:
            lines.append("")
            lines.append("Последние новые:")
            for r in fresh:
                bits = []
                if r.get("price"):
                    bits.append(f"{r['price']} € тёпл.")
                if r.get("size"):
                    bits.append(f"{_num_fmt(float(r['size']))} м²")
                if r.get("district"):
                    bits.append(str(r["district"]))
                head = " · ".join(bits)
                title = str(r.get("title") or "")[:80]
                link = html.escape(str(r.get("url") or ""), quote=True)
                row = f'• <a href="{link}">{html.escape(title)}</a>'
                if head:
                    row += f" — {html.escape(head)}"
                lines.append(row)
        ok = await send(http, cfg, chat_id, "\n".join(lines))
        if not ok:
            continue
        unode["summary_day"] = day
        await asyncio.sleep(0.4)
        n += 1
    if n:
        log.info("daily summary for %s sent to %d chat(s)", day, n)
    return n
