"""Listing card text and broadcast helper."""
from __future__ import annotations

from urllib.parse import quote_plus
import asyncio
import html
import portals
import re

from .ads import Ad, SOURCE_NAMES
from .telegram import send
from .util import _fmt_posted, _num_fmt, _priority_of
from .wbs import CHANCE_LABELS, jobcenter_chance, wbs_fit


def _district_hint(ad: Ad) -> str:
    d = (ad.district or "").strip()
    if d and d != "Berlin" and not d.isdigit():
        return d
    if ad.source in SOURCE_NAMES:
        return ""
    m = re.search(r"\|\s*([A-ZÄÖÜ][A-Za-zÄÖÜäöüß-]{2,})", ad.body or "")
    if m and m.group(1) not in ("Berlin", "Warmmiete", "Kaltmiete", "Zimmer"):
        return m.group(1)
    return ""


def google_maps_url(street: str, context: str = "", district: str = "") -> str:
    m = re.search(r"\b(1\d{4})\b", context or "")
    if m:
        place = f"{street}, {m.group(1)} Berlin"
    elif district:
        place = f"{street}, {district}, Berlin"
    else:
        place = f"{street}, Berlin"
    return "https://www.google.com/maps/search/?api=1&query=" + quote_plus(place)


def developer_of(ad: Ad) -> str:
    return ad.developer or SOURCE_NAMES.get(ad.source) or ad.source or "—"


def render(ad: Ad, index: int | None = None, cfg: dict | None = None,
           new: bool = False, posted: int | None = None,
           posted_exact: bool | None = None) -> str:
    title = ad.title[:160]
    if _priority_of(ad, cfg):
        title = f"⭐ {title}"
    if new:
        title = f"🆕 {title}"
    if index is not None:
        title = f"{index}. {title}"
    lines = [f"<b>{html.escape(title)}</b>"]
    if new:
        when = posted if posted is not None else ad.posted
        exact = (bool(posted_exact) if posted_exact is not None
                 else bool(ad.posted_exact if posted is None else True))
        when_txt = _fmt_posted(when, exact)
        if when_txt:
            lines.append(f"🕒 Выложена: {when_txt}")
    lines.append(f"🏢 Застройщик: {html.escape(developer_of(ad))}")
    street = ad.street or portals.extract_street(
        f"{ad.title} {ad.district or ''} {ad.body}")
    soft = False
    if not street:
        street = portals.extract_street(ad.title, with_number=False)
        soft = bool(street)
    district = _district_hint(ad)
    if street:
        url = google_maps_url(street, f"{ad.district or ''} {ad.title} {ad.body}",
                              district)
        tail = " (без номера дома)" if soft else ""
        lines.append(f'📍 Улица: {html.escape(street)}{tail} — '
                     f'<a href="{html.escape(url, quote=True)}">Google Maps</a>')
    else:
        lines.append("📍 Улица: не указана")
    lines.append(f"📐 Площадь: {_num_fmt(ad.size) + ' м²' if ad.size else 'не указана'}")
    lines.append(f"💶 Цена (тёплая): {f'{ad.price} €' if ad.price else 'не указана'}")
    if ad.rooms:
        lines.append(f"🚪 Комнат: {_num_fmt(ad.rooms)}")
    if district:
        lines.append(f"🗺 Район: {html.escape(district)}")
    if getattr(ad, "metro_min", None) is not None:
        st_name = getattr(ad, "metro_station", "") or ""
        metro = f"🚇 До метро: ~{ad.metro_min} мин"
        if st_name:
            metro += f" ({html.escape(st_name)})"
        lines.append(metro)
    _, wbs_text = wbs_fit(ad, int((cfg or {}).get("wbs_level") or 100))
    lines.append(f"📄 WBS: {html.escape(wbs_text)}")
    level, note = jobcenter_chance(ad, cfg or {})
    jc_line = f"🏛 Jobcenter: шанс {CHANCE_LABELS.get(level, level)}"
    if note:
        jc_line += f" ({html.escape(note)})"
    lines.append(jc_line)
    lines.append(f'🔗 <a href="{html.escape(ad.url, quote=True)}">Ссылка на квартиру</a>')
    return "\n".join(lines)


async def broadcast(http, cfg, st, text: str, reply_markup: dict | None = None):
    for chat_id in list(st["subs"]):
        await send(http, cfg, chat_id, text, reply_markup=reply_markup)
        await asyncio.sleep(0.4)
