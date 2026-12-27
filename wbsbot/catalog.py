"""User catalog listing, paging and sending pages."""
from __future__ import annotations

import asyncio

from .ads import _ad_is_berlin
from .filters import matches
from .geo import _to_ads
from .marks import _row_flat_marked
from .render import render
from .telegram import send
from .ui import _page_keyboard
from .users import user_cfg
from .util import _is_developer_ad, _priority_of


def _catalog_rows(st: dict, limit: int, cfg: dict | None = None,
                  chat_id=None) -> list[dict]:
    all_rows = st.get("listings") or {}
    rows = [r for r in all_rows.values()
            if isinstance(r, dict) and not r.get("removed") and _ad_is_berlin(r)]
    if chat_id is not None:
        legacy = st.get("hidden") or {}
        mine = (st.get("hidden_by_user") or {}).get(str(chat_id)) or {}
        rows = [r for r in rows
                if r.get("key") not in legacy and r.get("key") not in mine
                and not _row_flat_marked(st, chat_id, r, "hidden_by_user")]
    rows.sort(key=lambda r: (1 if _is_developer_ad(r) else 0,
                             1 if _priority_of(r, cfg) else 0,
                             r.get("ts") or 0),
              reverse=True)
    return rows[:limit]


def _user_catalog(st: dict, cfg: dict, chat_id, limit: int = 10000) -> list[dict]:
    """Listings that match this user's own filters and are not hidden by them."""
    ucfg = user_cfg(st, cfg, chat_id)
    rows = _catalog_rows(st, 100000, ucfg, chat_id)
    out: list[dict] = []
    for r in rows:
        ads = _to_ads([r])
        if ads and matches(ads[0], ucfg.get("filters") or {}, ucfg):
            out.append(r)
            if len(out) >= limit:
                break
    return out


def _catalog_chunks(cfg: dict, rows: list[dict], head: str) -> list[tuple[str, list[str]]]:
    chunks: list[tuple[str, list[str]]] = []
    cur = head
    keys: list[str] = []
    shown = 0
    for row in rows:
        ads = _to_ads([row])
        if not ads:
            continue
        shown += 1
        card = render(ads[0], index=shown, cfg=cfg)
        if len(cur) + len(card) + 2 > 3800 and cur != head:
            chunks.append((cur, keys))
            cur = card
            keys = [ads[0].key]
        else:
            cur = cur + "\n\n" + card
            keys.append(ads[0].key)
    if cur != head:
        chunks.append((cur, keys))
    return chunks


async def _send_catalog_page(http, cfg, st, chat_id: int, offset: int,
                             limit: int, head: str | None = None,
                             allow_more: bool = True) -> int:
    ucfg = user_cfg(st, cfg, chat_id)
    all_rows = _user_catalog(st, ucfg, chat_id)
    page = all_rows[offset:offset + limit]
    if not page:
        await send(http, cfg, chat_id, "Больше квартир в списке нет.")
        return 0
    if head is None:
        head = (f"Найдено под твои фильтры: {len(all_rows)}. "
                f"Показываю {offset + 1}–{offset + len(page)}.")
    chunks = _catalog_chunks(ucfg, page, head)
    total = len(all_rows)
    for idx, (text, keys) in enumerate(chunks):
        nxt = None
        if allow_more and idx == len(chunks) - 1 and offset + limit < total:
            nxt = offset + limit
        await send(http, cfg, chat_id, text,
                   reply_markup=_page_keyboard(keys, nxt, chat_id=chat_id, st=st))
        await asyncio.sleep(0.4)
    return len(chunks)
