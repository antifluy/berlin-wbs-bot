"""Apply letter generation and /apply."""
from __future__ import annotations

import asyncio
import html

from .ads import Ad
from .catalog import _user_catalog
from .geo import _to_ads
from .telegram import send
from .users import is_owner
from .util import _num_fmt


async def cmd_apply(http, cfg, chat_id: int, st: dict, rest: str):
    ad = None
    raw = rest.strip()
    if raw:
        try:
            n = int(raw)
        except ValueError:
            n = 0
        rows = _user_catalog(st, cfg, chat_id, 20)
        if 1 <= n <= len(rows):
            ads = _to_ads([rows[n - 1]])
            ad = ads[0] if ads else None
        elif n:
            await send(http, cfg, chat_id,
                       f"Нет квартиры №{n}. Посмотри /list и возьми номер оттуда.")
            return
    await _send_apply_letter(http, cfg, chat_id, ad, st)


async def _send_apply_letter(http, cfg, chat_id: int, ad: Ad | None = None,
                             st: dict | None = None):
    """Send the German application letter and document checklist for one flat
    (or the generic template when ad is None). Optional personal wording for
    the owner is read from state["owner_letter"], not from the code."""
    h = max(1, int(cfg.get("household_size") or 1))
    level = int(cfg.get("wbs_level") or 100)
    if h == 1:
        who = f"Ich bin 1 Person und habe einen Wohnberechtigungsschein (WBS {level})."
    else:
        who = f"Wir sind {h} Personen und haben einen Wohnberechtigungsschein (WBS {level})."
    if ad:
        subj = f"Bewerbung um die Wohnung: {ad.title[:90]}"
        bits = []
        if ad.price:
            bits.append(f"{ad.price} € warm")
        if ad.size:
            bits.append(f"{_num_fmt(ad.size)} m²")
        if ad.rooms:
            bits.append(f"{_num_fmt(ad.rooms)} Zimmer")
        if bits:
            subj += " – " + ", ".join(bits)
        obj = "die Wohnung (" + ", ".join(bits) + ")" if bits else "die oben genannte Wohnung"
    else:
        subj = "Bewerbung um die Wohnung: [название и параметры из объявления]"
        obj = "die oben genannte Wohnung"
    # Personal wording for the owner's letter lives only in the private state
    # (state["owner_letter"] = {"extra": "...", "traits": "..."}), never in code.
    extra = ""
    traits = "Ich bin zuverlässig, Nichtraucher/in und habe keine Mietschulden. "
    if st is not None and is_owner(st, chat_id, cfg):
        own = st.get("owner_letter")
        if isinstance(own, dict):
            extra = str(own.get("extra") or "")
            if extra and not extra.startswith(" "):
                extra = " " + extra
            own_traits = str(own.get("traits") or "").strip()
            if own_traits:
                traits = own_traits + " "
    letter = (
        f"Betreff: {subj}\n\n"
        "Sehr geehrte Damen und Herren,\n\n"
        f"hiermit bewerbe ich mich um {obj}. {who} Die Warmmiete liegt in meinem Budget.{extra}\n\n"
        f"{traits}Alle Unterlagen reiche ich sofort nach.\n\n"
        "Mit freundlichen Grüßen\n"
        "[Имя и фамилия]\n"
        "[Телефон]\n"
        "[E-Mail]"
    )
    head = "📝 <b>Готовый текст письма</b>"
    if ad:
        head += (f'\n🔗 <a href="{html.escape(ad.url, quote=True)}">'
                 f"{html.escape(ad.title[:100])}</a>")
    checks = (
        "📎 <b>Документы для отклика</b>\n"
        f"• WBS {level} — копия (Wohnberechtigungsschein)\n"
        "• Паспорт / Aufenthaltstitel\n"
        "• Доход: Bescheid Jobcenter или справка о зарплате за 3 месяца\n"
        "• Mietschuldenfreiheitsbescheinigung — справка об отсутствии долгов по аренде\n"
        "• Mieterselbstauskunft — анкета арендатора от Anbieter\n"
        "• Если есть: Schwerbehindertenausweis\n"
        "\n💡 Скопируй текст и отправь через форму или e-mail в объявлении. "
        "Перед отправкой вставь свои имя, телефон и почту."
    )
    await send(http, cfg, chat_id, head + "\n<pre>" + html.escape(letter) + "</pre>")
    await asyncio.sleep(0.4)
    await send(http, cfg, chat_id, checks)
